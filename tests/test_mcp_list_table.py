"""kanban_list opt-in format="table"."""

import json
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, McpToolError, TempDBTestCase


class TestListTable(TempDBTestCase):
    def setUp(self):
        super().setUp()
        a = k.add_task("alpha", repo="r", priority=1)
        k.add_task("beta", lane="owner")
        k.claim("W1", task_id=a["id"])
        k.update(a["id"], "W1", mr="r!7")

    def test_default_and_json_format_are_a_plain_list(self):
        with McpClient(self.dbpath) as mcp:
            default = mcp.tool("kanban_list")
            explicit = mcp.tool("kanban_list", format="json")
        self.assertIsInstance(default, list)
        self.assertEqual(default, explicit)

    def test_table_is_the_same_data_without_repeated_keys(self):
        # Rows zip back into the items; cells for fields an item dropped
        # (empty assignee/mrs/repo) re-materialize as "".
        with McpClient(self.dbpath) as mcp:
            items = mcp.tool("kanban_list")
            table = mcp.tool("kanban_list", format="table")
        self.assertEqual(set(table), {"columns", "rows"})
        filled = [dict(zip(table["columns"], row)) for row in table["rows"]]
        for item in items:
            self.assertIn({**{c: "" for c in table["columns"]}, **item}, filled)

    def test_table_keeps_empty_fields_as_empty_strings(self):
        with McpClient(self.dbpath) as mcp:
            table = mcp.tool("kanban_list", format="table")
        col = table["columns"].index("assignee")
        self.assertIn("", [row[col] for row in table["rows"]])
        for row in table["rows"]:
            self.assertEqual(len(row), len(table["columns"]))

    def test_table_is_smaller_than_json_for_a_long_board(self):
        for i in range(25):
            k.add_task(f"bulk task {i}", repo="r")
        with McpClient(self.dbpath) as mcp:
            as_json = len(json.dumps(mcp.tool("kanban_list"), separators=(",", ":")))
            as_table = len(json.dumps(mcp.tool("kanban_list", format="table"), separators=(",", ":")))
        self.assertLess(as_table, as_json * 0.7)

    def test_table_on_empty_board_still_has_columns(self):
        # No rows -> nothing optional can justify a column: the board reports
        # only the always-present base keys.
        with McpClient(self.dbpath) as mcp:
            table = mcp.tool("kanban_list", board="nothing-here", format="table")
        base = ["id", "status", "priority", "lane", "title", "updated_at"]
        self.assertEqual(table, {"columns": base, "rows": []})

    def test_table_with_full_uses_every_field(self):
        # A full list pages (#8050): both shapes are envelopes; the table is the `tasks` payload.
        with McpClient(self.dbpath) as mcp:
            full = mcp.tool("kanban_list", full=True)
            table = mcp.tool("kanban_list", full=True, format="table")
        self.assertEqual(full["total"], table["total"])
        table = table["tasks"]
        self.assertEqual([dict(zip(table["columns"], row)) for row in table["rows"]], full["tasks"])

    def test_unknown_format_is_an_error(self):
        with McpClient(self.dbpath) as mcp, self.assertRaises(McpToolError):
            mcp.tool("kanban_list", format="yaml")


if __name__ == "__main__":
    unittest.main()

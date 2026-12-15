"""Compact kanban_list items show blocked_by / progress only when they carry information."""

import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase

BASE = ["id", "status", "priority", "lane", "title", "updated_at"]  # empty assignee/mrs/repo drop out


class TestCompactDepsProgress(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.dep = k.add_task("dep")["id"]
        self.blocked = k.add_task("blocked", depends_on=[self.dep])["id"]
        self.plain = k.add_task("plain")["id"]

    def items(self, **args):
        with McpClient(self.dbpath) as mcp:
            rows = mcp.tool("kanban_list", **args)
        if isinstance(rows, dict):  # a paged/full call (#8050) is an envelope
            rows = rows["tasks"]
        return {t["id"]: t for t in rows}

    def test_blocked_task_lists_unfinished_dependencies(self):
        got = self.items()
        self.assertEqual(got[self.blocked]["blocked_by"], [self.dep])

    def test_finished_dependency_no_longer_blocks(self):
        k.claim("W1", task_id=self.dep)
        k.update(self.dep, "W1", status="in_progress")
        k.update(self.dep, "W1", status="done")
        self.assertNotIn("blocked_by", self.items()[self.blocked])

    def test_epic_lists_progress_as_done_total_pair(self):
        epic = k.add_task("epic")["id"]
        c1 = k.add_task("c1", parent_id=epic)["id"]
        k.add_task("c2", parent_id=epic)
        k.claim("W1", task_id=c1)
        k.update(c1, "W1", status="in_progress")
        k.update(c1, "W1", status="done")
        self.assertEqual(self.items()[epic]["progress"], [1, 2])

    def test_plain_tasks_gain_no_keys(self):
        k.add_task("epic")  # an epic elsewhere on the board must not leak keys into other rows
        got = self.items()
        self.assertEqual(list(got[self.plain]), BASE)
        self.assertEqual(list(got[self.dep]), BASE)

    def test_full_shape_keeps_blocked_by_and_progress(self):
        got = self.items(full=True)
        self.assertEqual(got[self.blocked]["blocked_by"], [self.dep])
        self.assertIn("progress", got[self.plain])  # full keeps the old always-present shape
        self.assertIsNone(got[self.plain]["progress"])


class TestTableColumns(TempDBTestCase):
    def table(self, **args):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_list", format="table", **args)
        return t["columns"], [dict(zip(t["columns"], r)) for r in t["rows"]]

    def test_no_extra_columns_when_nothing_needs_them(self):
        k.add_task("a")
        k.add_task("b")
        cols, _ = self.table()
        self.assertEqual(cols, BASE)

    def test_blocked_by_column_appears_when_a_row_is_blocked(self):
        a = k.add_task("a")["id"]
        b = k.add_task("b", depends_on=[a])["id"]
        cols, rows = self.table()
        self.assertEqual(cols, BASE + ["blocked_by"])
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id[b]["blocked_by"], [a])
        self.assertEqual(by_id[a]["blocked_by"], [])

    def test_progress_column_appears_for_an_epic(self):
        e = k.add_task("epic")["id"]
        k.add_task("child", parent_id=e)
        k.add_task("other")
        cols, rows = self.table()
        self.assertEqual(cols, BASE + ["progress"])
        by_title = {r["title"]: r for r in rows}
        self.assertEqual(by_title["epic"]["progress"], [0, 1])
        self.assertIsNone(by_title["other"]["progress"])

    def test_both_columns_and_row_width(self):
        a = k.add_task("a")["id"]
        k.add_task("b", depends_on=[a])
        e = k.add_task("epic")["id"]
        k.add_task("child", parent_id=e)
        cols, rows = self.table()
        self.assertEqual(cols, BASE + ["blocked_by", "progress"])
        self.assertEqual(len(rows), 4)

    def test_table_columns_follow_the_rows_returned_not_the_board(self):
        a = k.add_task("a", lane="owner")["id"]
        k.add_task("b", depends_on=[a])
        cols, rows = self.table(lane="owner")  # only the unblocked one is listed
        self.assertEqual(cols, BASE)
        self.assertEqual(len(rows), 1)

    def test_full_table_matches_json_tasks(self):
        # Both shapes page (#8050): envelopes whose `tasks` payloads carry the same data.
        a = k.add_task("a")["id"]
        k.add_task("b", depends_on=[a])
        with McpClient(self.dbpath) as mcp:
            full = mcp.tool("kanban_list", full=True)
            t = mcp.tool("kanban_list", full=True, format="table")
        t = t["tasks"]
        self.assertEqual([dict(zip(t["columns"], r)) for r in t["rows"]], full["tasks"])


if __name__ == "__main__":
    unittest.main()

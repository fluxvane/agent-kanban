"""kanban_list opt-in since=<event id> cursor."""

import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import McpClient, McpToolError, TempDBTestCase


def cursor_now():
    return k.last_event_id()


class TestListSince(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.a = k.add_task("alpha")["id"]
        self.b = k.add_task("beta")["id"]
        self.c = k.add_task("gamma")["id"]

    def ids(self, out):
        return sorted(t["id"] for t in out["tasks"])

    def test_without_since_output_is_unchanged(self):
        with McpClient(self.dbpath) as mcp:
            self.assertIsInstance(mcp.tool("kanban_list"), list)

    def test_since_zero_returns_everything_with_the_current_cursor(self):
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_list", since=0)
        self.assertEqual(self.ids(out), [self.a, self.b, self.c])
        self.assertEqual(out["cursor"], cursor_now())

    def test_no_changes_gives_empty_tasks_and_the_same_cursor(self):
        cur = cursor_now()
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_list", since=cur)
        self.assertEqual(out, {"cursor": cur, "tasks": []})

    def test_claim_and_note_return_exactly_that_task_and_advance_the_cursor(self):
        cur = cursor_now()
        k.claim("W1", task_id=self.b)
        k.update(self.b, "W1", note="working on it")
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_list", since=cur)
            self.assertEqual(self.ids(out), [self.b])
            self.assertGreater(out["cursor"], cur)
            self.assertEqual(out["cursor"], cursor_now())
            again = mcp.tool("kanban_list", since=out["cursor"])
        self.assertEqual(again, {"cursor": out["cursor"], "tasks": []})

    def test_note_on_another_task_is_picked_up_by_the_next_poll(self):
        with McpClient(self.dbpath) as mcp:
            first = mcp.tool("kanban_list", since=0)
            k.update(self.c, "MAIN", note="look at this")
            second = mcp.tool("kanban_list", since=first["cursor"])
        self.assertEqual(self.ids(second), [self.c])

    def test_closed_task_only_appears_when_the_filters_allow_it(self):
        cur = cursor_now()
        k.claim("W1", task_id=self.a)
        k.update(self.a, "W1", status="done", report="shipped")
        with McpClient(self.dbpath) as mcp:
            default = mcp.tool("kanban_list", since=cur)
            with_closed = mcp.tool("kanban_list", since=cur, include_closed=True)
            by_status = mcp.tool("kanban_list", since=cur, status="done")
        self.assertEqual(default["tasks"], [])
        self.assertEqual(self.ids(with_closed), [self.a])
        self.assertEqual(self.ids(by_status), [self.a])
        self.assertEqual(default["cursor"], with_closed["cursor"])

    def test_since_respects_other_filters_and_shapes(self):
        cur = cursor_now()
        k.update(self.a, "MAIN", note="x")
        k.update(self.b, "MAIN", note="y")
        with McpClient(self.dbpath) as mcp:
            none = mcp.tool("kanban_list", since=cur, lane="owner")
            full = mcp.tool("kanban_list", since=cur, full=True)
            table = mcp.tool("kanban_list", since=cur, format="table")
        self.assertEqual(none["tasks"], [])
        self.assertEqual(self.ids(full), [self.a, self.b])
        self.assertIn("description_preview", full["tasks"][0])  # a full list previews (#8050)
        self.assertNotIn("description", full["tasks"][0])
        self.assertEqual(set(table["tasks"]), {"columns", "rows"})
        self.assertEqual(len(table["tasks"]["rows"]), 2)

    def test_bad_cursor_is_an_error(self):
        with McpClient(self.dbpath) as mcp:
            for bad in (-1, "abc", True):
                with self.assertRaises(McpToolError, msg=repr(bad)):
                    mcp.tool("kanban_list", since=bad)

    def test_core_list_tasks_since(self):
        cur = cursor_now()
        k.update(self.c, "MAIN", note="z")
        self.assertEqual([t["id"] for t in k.list_tasks(board="default", since=cur)], [self.c])
        self.assertEqual(len(k.list_tasks(board="default", since=0)), 3)
        self.assertEqual(len(k.list_tasks(board="default")), 3)

    def test_total_counts_what_the_poll_matches(self):
        cur = cursor_now()
        k.update(self.b, "MAIN", note="y")
        k.update(self.b, "MAIN", note="y again")
        k.update(self.c, "MAIN", note="z")
        with McpClient(self.dbpath) as mcp:
            page = mcp.tool("kanban_list", since=cur, limit=1)
            rest = mcp.tool("kanban_list", since=cur, limit=1, offset=1)
            full = mcp.tool("kanban_list", since=cur, full=True)
            none = mcp.tool("kanban_list", since=cursor_now(), limit=1)
        self.assertEqual((page["total"], self.ids(page)), (2, [self.b]))
        self.assertEqual((rest["total"], self.ids(rest)), (2, [self.c]))
        self.assertEqual((full["total"], len(full["tasks"])), (2, 2))
        self.assertEqual((none["total"], none["tasks"]), (0, []))
        self.assertEqual(k.count_tasks(board="default", since=cur, q="beta"), 1)
        self.assertEqual(k.count_tasks(board="default"), 3)

    def test_an_older_server_that_cannot_count_by_since_still_answers(self):
        calls = []

        class OldServer:
            def count_tasks(self, **kw):
                calls.append(kw)
                if "since" in kw:
                    raise ValueError("bad arguments for count_tasks: got an unexpected keyword argument 'since'")
                return 9

        old = OldServer()
        with mock.patch.object(mcp_server, "k", old), mock.patch.object(mcp_server, "REMOTE", old):
            self.assertEqual(mcp_server._total({"board": "b"}, 5), 9)
        self.assertEqual(calls, [{"board": "b", "since": 5}, {"board": "b"}])


if __name__ == "__main__":
    unittest.main()

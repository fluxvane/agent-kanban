"""List paging (#8050): --full lists page by default with a total, limit/offset page explicitly,
fields projects, and full lists ship description_preview (full text stays with show/get). A compact list is
capped at one page too: it stays a bare list while everything fits, and becomes the paged envelope when not."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import TempDBTestCase


def call_tool(name, args):
    sent = []
    mcp_server.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        lambda id_, result=None, error=None: sent.append((result, error)),
    )
    result, error = sent[0]
    assert error is None, error
    return result.get("isError", False), result["content"][0]["text"]


class TestCorePaging(TempDBTestCase):
    def setUp(self):
        super().setUp()
        for i in range(5):
            k.add_task(f"task {i}", "d" * 300)

    def test_limit_and_offset(self):
        page1 = k.list_tasks(limit=2)
        page2 = k.list_tasks(limit=2, offset=2)
        self.assertEqual([t["title"] for t in page1], ["task 0", "task 1"])
        self.assertEqual([t["title"] for t in page2], ["task 2", "task 3"])
        self.assertEqual(k.list_tasks(limit=2, offset=99), [])

    def test_count_matches_the_filters(self):
        self.assertEqual(k.count_tasks(), 5)
        self.assertEqual(k.count_tasks(q="task 3"), 1)
        self.assertEqual(k.count_tasks(status="done"), 0)

    def test_limit_is_validated(self):
        for bad in (-1, "x", True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                k.list_tasks(limit=bad)
        with self.assertRaisesRegex(ValueError, "at most 1000"):
            k.list_tasks(limit=1001)
        with self.assertRaisesRegex(ValueError, "offset"):
            k.list_tasks(limit=1, offset=-1)

    def test_unpaged_is_unchanged(self):
        self.assertEqual(len(k.list_tasks()), 5)
        self.assertEqual(len(k.list_tasks(limit=None)), 5)


class TestMcpPaging(TempDBTestCase):
    def setUp(self):
        super().setUp()
        for i in range(105):
            k.add_task(f"bulk {i}", "x" * 300)

    def test_compact_list_that_fits_one_page_stays_bare(self):
        is_error, text = call_tool("kanban_list", {"query": "bulk 10"})  # bulk 10, bulk 100..104
        self.assertFalse(is_error, text)
        rows = json.loads(text)
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 6)

    def test_compact_list_over_one_page_is_capped_with_a_total(self):
        is_error, text = call_tool("kanban_list", {})
        self.assertFalse(is_error, text)
        env = json.loads(text)
        self.assertEqual((env["total"], env["limit"], env["offset"]), (105, 100, 0))
        self.assertEqual(len(env["tasks"]), 100)
        self.assertEqual(env["tasks"][0]["title"], "bulk 0")
        self.assertNotIn("description_preview", env["tasks"][0])  # still the compact item

    def test_compact_list_of_exactly_one_page_stays_bare(self):
        for t in k.list_tasks(limit=5, offset=100):
            k.update(t["id"], "MAIN", status="cancelled")
        rows = json.loads(call_tool("kanban_list", {})[1])
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 100)

    def test_offset_alone_pages_a_compact_list(self):
        env = json.loads(call_tool("kanban_list", {"offset": 100})[1])
        self.assertEqual((env["total"], env["limit"], env["offset"]), (105, 100, 100))
        self.assertEqual([t["title"] for t in env["tasks"]], [f"bulk {i}" for i in range(100, 105)])

    def test_capped_compact_table_is_the_envelopes_tasks(self):
        env = json.loads(call_tool("kanban_list", {"format": "table"})[1])
        self.assertEqual(env["total"], 105)
        self.assertEqual(len(env["tasks"]["rows"]), 100)
        self.assertIn("title", env["tasks"]["columns"])

    def test_compact_since_poll_is_not_capped(self):
        env = json.loads(call_tool("kanban_list", {"since": 0})[1])
        self.assertEqual(set(env), {"cursor", "tasks"})
        self.assertEqual(len(env["tasks"]), 105)
        env = json.loads(call_tool("kanban_list", {"since": 0, "offset": 3})[1])  # offset alone does not page a poll
        self.assertEqual(set(env), {"cursor", "tasks"})
        self.assertEqual(len(env["tasks"]), 102)

    def test_full_list_pages_by_default_with_a_total(self):
        is_error, text = call_tool("kanban_list", {"full": True})
        self.assertFalse(is_error, text)
        env = json.loads(text)
        self.assertEqual(env["total"], 105)
        self.assertEqual(env["limit"], 100)
        self.assertEqual(env["offset"], 0)
        self.assertEqual(len(env["tasks"]), 100)

    def test_full_list_ships_previews_not_descriptions(self):
        env = json.loads(call_tool("kanban_list", {"full": True})[1])
        first = env["tasks"][0]
        self.assertNotIn("description", first)
        self.assertEqual(first["description_preview"], "x" * 200)
        env = json.loads(call_tool("kanban_list", {"full": True, "with_description": True})[1])
        self.assertEqual(env["tasks"][0]["description"], "x" * 300)

    def test_explicit_pages(self):
        env = json.loads(call_tool("kanban_list", {"limit": 10, "offset": 100})[1])
        self.assertEqual((env["total"], env["limit"], env["offset"]), (105, 10, 100))
        self.assertEqual(len(env["tasks"]), 5)
        self.assertEqual(env["tasks"][0]["title"], "bulk 100")

    def test_fields_project_and_validate(self):
        env = json.loads(call_tool("kanban_list", {"limit": 3, "fields": "id,title"})[1])
        self.assertEqual([set(t) for t in env["tasks"]], [{"id", "title"}] * 3)
        is_error, text = call_tool("kanban_list", {"fields": "id,nope"})
        self.assertTrue(is_error)
        self.assertIn("unknown field(s) nope", text)

    def test_fields_include_full_shape_keys(self):
        env = json.loads(call_tool("kanban_list", {"full": True, "limit": 2, "fields": "id,ancestors,lease_secs"})[1])
        self.assertEqual([set(t) for t in env["tasks"]], [{"id", "ancestors", "lease_secs"}] * 2)

    def test_since_and_paging_together(self):
        env = json.loads(call_tool("kanban_list", {"since": 0, "limit": 2})[1])
        self.assertIn("cursor", env)
        self.assertEqual(env["total"], 105)
        self.assertEqual(len(env["tasks"]), 2)


class TestCliPaging(TempDBTestCase):
    def setUp(self):
        super().setUp()
        for i in range(105):
            k.add_task(f"bulk {i}", "x" * 300)

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=180,
        )

    def test_full_json_pages_with_a_total_and_previews(self):
        r = self._run("list", "--all", "--full", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertEqual((env["total"], env["limit"]), (105, 100))
        self.assertEqual(len(env["tasks"]), 100)
        self.assertEqual(env["tasks"][0]["description_preview"], "x" * 200)
        self.assertNotIn("description", env["tasks"][0])

    def test_with_description_restores_full_text(self):
        r = self._run("list", "--all", "--full", "--with-description", "--json")
        env = json.loads(r.stdout)
        self.assertEqual(env["tasks"][0]["description"], "x" * 300)

    def test_explicit_page_and_fields(self):
        r = self._run("list", "--all", "--limit", "3", "--offset", "102", "--fields", "id,title", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertEqual(env["total"], 105)
        self.assertEqual([set(t) for t in env["tasks"]], [{"id", "title"}] * 3)

    def test_text_mode_footer(self):
        r = self._run("list", "--limit", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("showing 2 of 105", r.stdout)
        r = self._run("list", "--query", "bulk 10")
        self.assertIn("\n6 task(s)", r.stdout)

    def test_compact_text_list_is_capped_with_a_footer(self):
        r = self._run("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("\n#") + r.stdout.startswith("#"), 100)
        self.assertIn("showing 100 of 105 task(s); page with --offset 100", r.stdout)
        r = self._run("list", "--offset", "100")
        self.assertEqual(r.stdout.count("\n#") + r.stdout.startswith("#"), 5)
        self.assertIn("showing 5 of 105 task(s)", r.stdout)

    def test_compact_json_list_is_capped_with_a_total(self):
        r = self._run("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertEqual((env["total"], env["limit"], env["offset"]), (105, 100, 0))
        self.assertEqual(len(env["tasks"]), 100)
        r = self._run("list", "--json", "--format", "table")
        env = json.loads(r.stdout)
        self.assertEqual((env["total"], len(env["tasks"]["rows"])), (105, 100))

    def test_compact_json_list_that_fits_stays_bare(self):
        r = self._run("list", "--query", "bulk 10", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 6)


if __name__ == "__main__":
    unittest.main()

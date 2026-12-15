"""List paging (#8050): --full lists page by default with a total, limit/offset page explicitly,
fields projects, and full lists ship description_preview (full text stays with show/get)."""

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

    def test_compact_list_is_still_bare_and_unbounded(self):
        is_error, text = call_tool("kanban_list", {})
        self.assertFalse(is_error, text)
        self.assertEqual(len(json.loads(text)), 105)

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
        r = self._run("list")
        self.assertIn("105 task(s)", r.stdout)


if __name__ == "__main__":
    unittest.main()

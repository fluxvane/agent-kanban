"""Text search on `list` (#8040): core q matching (title/description, case-insensitive, wildcards are
literal), the CLI --query flag and the MCP query argument."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import TempDBTestCase


class TestListQuery(TempDBTestCase):
    def setUp(self):
        super().setUp()
        k.add_task("Board description for advisers", "a brief about the board")
        k.add_task("unrelated work", "nothing here")
        k.add_task("100% done", "percent")
        k.add_task("1000 done", "thousand")
        k.add_task("a_b literal", "underscore")
        k.add_task("axb wildcard bait", "x")
        self.closed = k.add_task("board description closed")
        k.update(self.closed["id"], "MAIN", status="done")

    def titles(self, **kw):
        return [t["title"] for t in k.list_tasks(**kw)]

    def test_matches_title_and_description_case_insensitively(self):
        self.assertEqual(self.titles(q="BOARD DESC"), ["Board description for advisers"])
        self.assertEqual(self.titles(q="brief about"), ["Board description for advisers"])

    def test_closed_tasks_stay_excluded_unless_asked(self):
        self.assertEqual(
            self.titles(q="board description", include_closed=True),
            [
                "Board description for advisers",
                "board description closed",
            ],
        )

    def test_wildcards_are_literal(self):
        self.assertEqual(self.titles(q="100%"), ["100% done"])
        self.assertEqual(self.titles(q="a_b"), ["a_b literal"])

    def test_query_combines_with_other_filters(self):
        self.assertEqual(self.titles(q="done", lane="worker"), ["100% done", "1000 done"])
        self.assertEqual(self.titles(q="done", lane="owner"), [])

    def test_no_match_is_empty(self):
        self.assertEqual(k.list_tasks(q="no such text anywhere"), [])


def call_tool(name, args):
    sent = []
    mcp_server.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        lambda id_, result=None, error=None: sent.append((result, error)),
    )
    result, error = sent[0]
    assert error is None, error
    return result.get("isError", False), result["content"][0]["text"]


class TestQuerySurfaces(TempDBTestCase):
    def setUp(self):
        super().setUp()
        k.add_task("Board description for advisers", "a brief")
        k.add_task("unrelated", "nothing")

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=120,
        )

    def test_cli_query(self):
        r = self._run("list", "--query", "board desc", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([t["title"] for t in json.loads(r.stdout)], ["Board description for advisers"])
        r = self._run("list", "--query", "BOARD DESC")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Board description for advisers", r.stdout)
        self.assertNotIn("unrelated", r.stdout)

    def test_mcp_query(self):
        is_error, text = call_tool("kanban_list", {"query": "board desc"})
        self.assertFalse(is_error, text)
        self.assertEqual([t["title"] for t in json.loads(text)], ["Board description for advisers"])
        is_error, text = call_tool("kanban_list", {"query": "nothing matches this"})
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text), [])


if __name__ == "__main__":
    unittest.main()

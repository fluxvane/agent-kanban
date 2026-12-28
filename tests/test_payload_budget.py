"""Deterministic size budgets for what an agent pays in tokens.

No timing here (flaky); only byte counts of payloads on a fixed seeded DB. A budget failure means the
payload grew: if the growth is intended, raise the number and say why in the commit message.
"""

import contextlib
import io
import json
import unittest
from pathlib import Path

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from agent_kanban.core import boards
from tests.helpers import TempDBTestCase

ROOT = Path(__file__).resolve().parent.parent
N_TASKS = 30

# Bytes; ~10% headroom over the measured value on the fixed seed below.
# before compaction (indent=2, long descriptions, float timestamps): tools/list 6508, list item 248, agents row
# 158, SKILL.md 11808. After: tools/list 4057, list item 181, agents row 92, SKILL.md 3196.
# SKILL.md 3196 -> 3638 (+442 B, ~110 tokens, raised 3300 -> 3700): the monitoring paragraph that
# tells agents to poll `kanban_list since=<cursor>` (~30 B/poll instead of ~2.6 KB for the whole board).
# empty fields (assignee/mrs/repo/open_task_ids/last_event) drop out of compact shapes and
# tool descriptions shrink: tools/list 4012, list item 148, agents row 75.
BUDGET = {
    # tools_list: 4300 -> 4700 (#8038) -> 5150 (#65 attach/render) -> 5550 (#8041 blocker_kind props;
    # 5207 B measured on the merged tree) -> 5750 (backlog: the status in two enums, kanban_add status,
    # one clause each in the list and add descriptions) -> 7750 (the three docs tools, 1.75 KB, nearly all of it
    # argument schemas; 7510 B measured) -> 9200 (releases: the three kanban_release_* tools and the `release`
    # property of add/update/list, +1.6 KB, again mostly argument schemas; 9112 B measured) -> 9450 (kanban_update
    # edits an existing card: title, description, parent_id, add/remove_depends_on; 9366 B measured on the merged tree)
    # -> 9550 (the `due_date` property of add/update and its format; 9467 B measured) -> 9850 (the human status, the
    # history of a doc, and when a list is paged; 9749 B measured).
    "tools_list": 9850,
    # 148 -> 173 B (raised 170 -> 185): a leased row now carries lease_expires_at, so a second
    # orchestrator sees the holder AND until when before claiming (ticket #8039).
    "list_item": 185,  # one compact kanban_list item as it appears on the wire
    "agents_row": 100,  # one compact kanban_agents row
    # 3700 -> 3950: when to hand a task to a person (status human), the step every stuck agent needs.
    "skill_md": 3950,
}
LIST_KEYS = ["id", "status", "priority", "lane", "title", "updated_at"]  # guaranteed keys; empty fields drop


def _wire(req):
    """The exact line the MCP server writes for `req`."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_server.handle({"jsonrpc": "2.0", "id": 1, **req})
    return buf.getvalue()


def tool_text(name, **args):
    return json.loads(_wire({"method": "tools/call", "params": {"name": name, "arguments": args}}))["result"][
        "content"
    ][0]["text"]


class TestPayloadBudget(TempDBTestCase):
    def setUp(self):
        super().setUp()
        boards._reset_cache()
        self._old_board = mcp_server.BOARD, mcp_server.BOARD_SOURCE
        mcp_server.BOARD, mcp_server.BOARD_SOURCE = "default", "env"
        for i in range(1, N_TASKS + 1):
            t = k.add_task(
                f"Task {i:02d}: implement feature {i % 7} in the bench repo",
                "d" * 400,
                repo="bench-repo",
                priority=1 + i % 3,
            )
            if i % 3 == 0:
                k.claim(f"W{i % 4 + 1}", task_id=t["id"])
            if i % 6 == 0:
                k.update(t["id"], f"W{i % 4 + 1}", status="in_progress", note="working")
        for n in range(1, 5):
            k.heartbeat(f"W{n}", None, "hb")
        # Fixed-width timestamps so byte counts do not wobble with the wall clock.
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET created_at=1790790624.098958, updated_at=1790790624.098958")
            c.execute("UPDATE presence SET last_seen=1790790624.098958")

    def tearDown(self):
        mcp_server.BOARD, mcp_server.BOARD_SOURCE = self._old_board
        super().tearDown()

    def test_tools_list_budget(self):
        size = len(_wire({"method": "tools/list"}).encode())
        self.assertLessEqual(size, BUDGET["tools_list"], f"tools/list is {size} B")

    def test_compact_list_item_budget(self):
        text = tool_text("kanban_list")
        items = json.loads(text)
        self.assertEqual(len(items), N_TASKS)
        per_item = len(text.encode()) / len(items)
        self.assertLessEqual(per_item, BUDGET["list_item"], f"compact list item averages {per_item:.0f} B")

    def test_compact_list_without_deps_or_epics_pays_nothing_extra(self):
        # blocked_by/progress: blocked_by/progress and empty assignee/mrs ride along only when present;
        # this board has no deps/epics, every task carries a repo, a third carry an assignee (and a lease).
        optional = {"assignee", "mrs", "repo", "lease_expires_at", "blocked_by", "progress"}
        items = json.loads(tool_text("kanban_list"))
        for item in items:
            self.assertLessEqual(set(item), set(LIST_KEYS) | optional)
            self.assertLessEqual(set(LIST_KEYS), set(item))
        table = json.loads(tool_text("kanban_list", format="table"))
        # Columns keep the canonical order: repo+assignee+lease have data, mrs/blocked_by/progress do not.
        self.assertEqual(
            table["columns"],
            ["id", "status", "priority", "lane", "assignee", "title", "repo", "lease_expires_at", "updated_at"],
        )

    def test_compact_list_with_dep_and_epic_stays_within_budget(self):
        k.add_task("dependent", "d", repo="bench-repo", depends_on=[1])
        epic = k.add_task("epic", "d", repo="bench-repo")
        k.add_task("child", "d", repo="bench-repo", parent_id=epic["id"])
        text = tool_text("kanban_list")
        items = json.loads(text)
        self.assertEqual(
            {"blocked_by", "progress", "assignee", "repo", "lease_expires_at"},
            {key for i in items for key in i} - set(LIST_KEYS),
        )
        per_item = len(text.encode()) / len(items)
        self.assertLessEqual(per_item, BUDGET["list_item"], f"compact list item averages {per_item:.0f} B")

    def test_compact_agents_row_budget(self):
        text = tool_text("kanban_agents")
        rows = json.loads(text)
        self.assertTrue(rows)
        per_row = len(text.encode()) / len(rows)
        self.assertLessEqual(per_row, BUDGET["agents_row"], f"agent row averages {per_row:.0f} B")

    def test_mcp_text_is_not_indented(self):
        for name in ("kanban_list", "kanban_agents", "kanban_context"):
            self.assertNotIn("\n", tool_text(name), name)

    def test_skill_md_budget(self):
        size = len((ROOT / "skills/agent-kanban/SKILL.md").read_bytes())
        self.assertLessEqual(size, BUDGET["skill_md"], f"SKILL.md is {size} B")


if __name__ == "__main__":
    unittest.main()

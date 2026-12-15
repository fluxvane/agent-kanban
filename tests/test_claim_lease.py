"""Claiming over an expired lease (#8039): the steal requires a note for the audit trail, the refusal
names the holder and when they were last touched, and the compact shapes show until when a task is held."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import TempDBTestCase


def call_tool(name, args):
    """(is_error, text) of one tools/call through the shared dispatcher."""
    sent = []
    mcp_server.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        lambda id_, result=None, error=None: sent.append((result, error)),
    )
    result, error = sent[0]
    assert error is None, error
    return result.get("isError", False), result["content"][0]["text"]


class TestForceSteal(TempDBTestCase):
    def _expired(self, lease=5, advance=11):
        clock = self.fake_clock()
        t = k.add_task("held then dropped")
        k.claim("W1", t["id"], lease_secs=lease)
        clock.advance(advance)
        return clock, t

    def test_force_without_a_note_is_refused(self):
        clock, t = self._expired()
        with self.assertRaisesRegex(ValueError, "force=true requires a note"):
            k.claim("W2", t["id"], force=True)
        self.assertEqual(k.get_task(t["id"])["assignee"], "W1")  # nothing was stolen

    def test_force_with_a_note_steals_and_records_it(self):
        clock, t = self._expired()
        out = k.claim("W2", t["id"], force=True, note="W1 is gone (no heartbeat for an hour)")
        self.assertEqual(out["assignee"], "W2")
        stolen = [e for e in k.get_task(t["id"])["events"] if e["kind"] == "stolen"]
        self.assertEqual(len(stolen), 1)
        self.assertIn("from=W1", stolen[0]["message"])
        self.assertIn("note=W1 is gone", stolen[0]["message"])

    def test_force_on_a_todo_task_needs_no_note(self):
        t = k.add_task("fresh")
        out = k.claim("W2", t["id"], force=True)
        self.assertEqual(out["assignee"], "W2")

    def test_refusal_names_the_holder_and_the_last_touch(self):
        _, t = self._expired(lease=5, advance=11)
        with self.assertRaises(ValueError) as cm:
            k.claim("W2", t["id"])
        msg = str(cm.exception)
        self.assertIn("by W1", msg)
        self.assertIn("expired", msg)
        self.assertIn("last touched", msg)
        self.assertIn("note", msg)  # it tells the stealer a note is needed

    def test_lease_expiry_is_visible_in_the_compact_shapes(self):
        self.fake_clock()
        t = k.add_task("held")
        claimed = k.claim("W1", t["id"], lease_secs=600)
        self.assertEqual(k.compact(claimed)["lease_expires_at"], claimed["lease_expires_at"])
        item = k.compact_list_item(k.list_tasks()[0])
        self.assertEqual(item["lease_expires_at"], claimed["lease_expires_at"])
        # once the task leaves the leased statuses nobody pays for the field
        k.update(t["id"], "W1", status="done")
        self.assertNotIn("lease_expires_at", k.compact_list_item(k.list_tasks(include_closed=True)[0]))
        self.assertNotIn("lease_expires_at", k.compact(k.get_task(t["id"])))


class TestForceStealSurfaces(TempDBTestCase):
    def _expire(self, tid):
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET lease_expires_at = lease_expires_at - 1000 WHERE id=%s", (tid,))

    def test_mcp_claim_force_needs_a_note_too(self):
        t = k.add_task("held")
        k.claim("W1", t["id"], lease_secs=5)
        self._expire(t["id"])
        is_error, text = call_tool("kanban_claim", {"agent": "W2", "id": t["id"], "force": True})
        self.assertTrue(is_error)
        self.assertIn("requires a note", text)
        is_error, text = call_tool("kanban_claim", {"agent": "W2", "id": t["id"], "force": True, "note": "holder gone"})
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text)["assignee"], "W2")

    def test_cli_claim_force_needs_the_note_flag(self):
        t = k.add_task("held")
        k.claim("W1", t["id"], lease_secs=5)
        self._expire(t["id"])
        env = {**os.environ, "KANBAN_DATABASE_URL": self.dbpath}

        def run(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_kanban", *args], capture_output=True, text=True, env=env, timeout=120
            )

        r = run("claim", "W2", "--id", str(t["id"]), "--force")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("requires a note", r.stdout + r.stderr)
        r = run("claim", "W2", "--id", str(t["id"]), "--force", "--note", "holder gone")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(k.get_task(t["id"])["assignee"], "W2")


if __name__ == "__main__":
    unittest.main()

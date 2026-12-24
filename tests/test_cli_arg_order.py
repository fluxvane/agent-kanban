"""CLI argument order: `ID AGENT` and `AGENT ID` both work, `get` aliases `show`, and a bare
`hb` inside a bound worktree uses the binding."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import TempDBTestCase


class TestCliArgOrder(TempDBTestCase):
    def _run(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            cwd=cwd,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def _add(self, title="t"):
        r = self._run("add", title)
        self.assertEqual(r.returncode, 0, r.stderr)
        return int(r.stdout.split("#")[1])

    def test_update_accepts_agent_first(self):
        tid = self._add()
        self._run("claim", "W1", "--id", str(tid))
        r = self._run("update", "W1", str(tid), "--status", "in_progress", "--note", "x")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(self._run("show", str(tid), "--full").stdout)
        self.assertEqual(t["status"], "in_progress")

    def test_done_accepts_agent_first(self):
        tid = self._add()
        self._run("claim", "W1", "--id", str(tid))
        r = self._run("done", "W1", str(tid), "--report", "r")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self._run("show", str(tid)).stdout)["status"], "done")

    def test_claim_accepts_id_first(self):
        tid = self._add()
        r = self._run("claim", str(tid), "W1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self._run("show", str(tid)).stdout)["assignee"], "W1")

    def test_hb_accepts_both_orders(self):
        tid = self._add()
        self._run("claim", "W1", "--id", str(tid))
        for args in (("hb", str(tid), "W1", "--note", "a"), ("hb", "W1", "--task", str(tid))):
            r = self._run(*args)
            self.assertEqual(r.returncode, 0, f"{args}: {r.stderr}")

    def test_hb_defaults_to_worktree_binding(self):
        tid = self._add()
        self._run("claim", "W1", "--id", str(tid))
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, ".agent-kanban.toml"), "w") as f:
                f.write(f'agent = "W1"\ntask = {tid}\n')
            r = self._run("hb", "--note", "bound", cwd=d)
            self.assertEqual(r.returncode, 0, r.stderr)
        agents = self._run("agents", "--all").stdout
        self.assertIn("W1", agents)

    def test_get_is_show(self):
        tid = self._add()
        a = json.loads(self._run("show", str(tid)).stdout)
        b = json.loads(self._run("get", str(tid)).stdout)
        self.assertEqual(a, b)
        full = json.loads(self._run("get", str(tid), "--full").stdout)
        self.assertIn("events", full)

    def test_two_task_ids_are_rejected(self):
        tid = self._add()
        r = self._run("update", str(tid), str(tid + 1), "--status", "in_progress")
        self.assertEqual(r.returncode, 2)
        self.assertTrue(r.stderr.startswith("error:"), r.stderr)


if __name__ == "__main__":
    unittest.main()

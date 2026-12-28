"""The `human` status: work that waits for a person. An agent hands a task over with its question, the person finds it
in the inbox, and the answer goes back with the task."""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from agent_kanban import core as k
from agent_kanban.client import doctor
from agent_kanban.integrations import notify
from agent_kanban.storage import gc
from tests.helpers import McpClient, McpToolError, TempDBTestCase, WebServer

ROOT = Path(__file__).resolve().parent.parent


class TestHumanModel(TempDBTestCase):
    def held(self, agent="W1", **fields):
        t = k.add_task("deploy", **fields)
        return k.claim(agent, t["id"])["id"]

    def test_it_is_active_work_that_nobody_leases(self):
        self.assertIn("human", k.STATUSES)
        self.assertIn("human", k.ACTIVE)
        tid = self.held()
        t = k.update(tid, "W1", "human", note="Which region?")
        self.assertEqual((t["status"], t["assignee"], t["lease_expires_at"]), ("human", "W1", None))
        self.assertEqual([x["id"] for x in k.list_tasks()], [tid])

    def test_an_agent_must_say_what_it_needs(self):
        tid = self.held()
        for note in (None, "", "  "):
            with self.subTest(note=note), self.assertRaisesRegex(ValueError, "human needs a note"):
                k.update(tid, "W1", "human", note=note)
        with self.assertRaisesRegex(ValueError, "human needs a note"):
            k.update(tid, "MAIN", "human")
        self.assertEqual(k.update(tid, "OWNER", "human")["status"], "human", "a person moves a card freely")

    def test_a_worker_hands_over_and_takes_back_its_own_task(self):
        for before in ("in_progress", "waiting_ci", "review"):
            tid = self.held()
            k.update(tid, "W1", before)
            k.update(tid, "W1", "human", note="q")
            with self.assertRaisesRegex(ValueError, "human -> done not allowed"):
                k.update(tid, "W1", "done")
            with self.assertRaisesRegex(ValueError, "not the assignee"):
                k.update(tid, "W2", "in_progress")
            self.assertEqual(k.update(tid, "W1", "in_progress", note="answered in chat")["status"], "in_progress")
        tid = self.held()
        k.update(tid, "W1", "blocked", blocker_kind="decision")
        self.assertEqual(k.update(tid, "W1", "human", note="q")["blocker_kind"], "")

    def test_claim_leaves_it_alone(self):
        tid = self.held()
        k.update(tid, "W1", "human", note="q")
        self.assertIsNone(k.claim("W2"))
        with self.assertRaisesRegex(ValueError, "is human by W1"):
            k.claim("W2", tid, force=True, note="mine")

    def test_the_answer_sends_it_back_to_the_queue_and_remembers_the_agent(self):
        tid = self.held()
        k.update(tid, "W1", "human", note="Which region?")
        t = k.update(tid, "OWNER", "todo", note="eu-west-1")
        self.assertEqual((t["status"], t["assignee"], t["resume_hint"]), ("todo", "", "W1"))
        self.assertEqual(t["events"][0]["message"], "eu-west-1")
        self.assertEqual(k.claim("W2")["id"], tid)

    def test_inbox(self):
        clock = self.fake_clock()
        tid = self.held(lane="worker")
        k.update(tid, "W1", "human", note="Which region?")
        k.update(tid, "MAIN", note="a later remark")
        mine = k.add_task("sign the contract", lane="owner", status="human", description="by Friday")["id"]
        clock.advance(3600)  # W1 went away: the task still waits for the person, not for W1
        out = k.needs_me()
        self.assertEqual([(t["id"], t["question"]) for t in out["human"]], [(tid, "Which region?"), (mine, "")])
        self.assertEqual((out["owner_todo"], out["stale_holders"], out["total"]), ([], [], 2))

    def test_the_newest_question_counts(self):
        tid = self.held()
        k.update(tid, "W1", "human", note="first")
        k.update(tid, "W1", "in_progress")
        k.update(tid, "W1", "human", note="second")
        self.assertEqual(k.needs_me()["human"][0]["question"], "second")

    def test_a_silent_agent_is_not_stuck_but_not_forgotten(self):
        clock = self.fake_clock()
        tid = self.held()
        k.update(tid, "W1", "human", note="q")
        clock.advance(400 * 86400)
        gc.run(now=clock())
        self.assertIn("W1", [a["name"] for a in k.agents()], "it still holds an open task")
        self.assertNotIn(str(tid), doctor.check_stuck()["message"])

    def test_notification(self):
        sent = []
        self.addCleanup(setattr, notify, "send", notify.send)
        notify.send = lambda title, body: sent.append((title, body))
        notify._reset()
        self.addCleanup(notify._reset)
        notify.poll()
        tid = self.held()
        k.update(tid, "W1", "human", note="Which region?")
        k.add_task("call the bank", status="human")
        notify.poll()
        self.assertEqual([t for t, _ in sent], ["Waiting for you", "Waiting for you"])
        self.assertIn("Which region?", sent[0][1])


class TestHumanSurfaces(TempDBTestCase):
    def test_web(self):
        with WebServer() as web:
            status, _, t = web.request("POST", "/api/add", {"title": "call", "board": "default", "status": "human"})
            self.assertEqual((status, t["status"]), (200, "human"))
            self.assertEqual(web.request("GET", "/api/needs-me?board=default")[2]["human"][0]["id"], t["id"])
            body = {"id": t["id"], "status": "todo", "note": "go ahead"}
            self.assertEqual(web.request("POST", "/api/update", body)[2]["status"], "todo")

    def test_mcp(self):
        with McpClient(self.dbpath) as mcp:
            tid = mcp.tool("kanban_add", title="x")["id"]
            mcp.tool("kanban_claim", agent="W1", id=tid)
            with self.assertRaisesRegex(McpToolError, "human needs a note"):
                mcp.tool("kanban_update", id=tid, agent="W1", status="human")
            mcp.tool("kanban_update", id=tid, agent="W1", status="human", note="Which region?")
            self.assertEqual(mcp.tool("kanban_list", status="human")[0]["id"], tid)
            self.assertEqual(mcp.tool("kanban_add", title="y", status="human")["status"], "human")

    def test_cli(self):
        def run(*args):
            env = {**os.environ, "KANBAN_DATABASE_URL": self.dbpath}
            return subprocess.run(
                [sys.executable, "-m", "agent_kanban", *args], capture_output=True, text=True, env=env, timeout=60
            )

        self.assertEqual(run("add", "x", "--status", "human").returncode, 0)
        self.assertIn("[human", run("list", "--status", "human").stdout)
        run("add", "y")
        run("claim", "W1", "--id", "2")
        r = run("update", "2", "W1", "--status", "human")
        self.assertEqual(r.returncode, 2)
        self.assertIn("human needs a note", r.stderr)
        self.assertEqual(run("update", "2", "W1", "--status", "human", "--note", "q").returncode, 0)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_inbox_page(self):
        r = subprocess.run(
            ["node", str(ROOT / "tests/js/human_test.js")], capture_output=True, text=True, timeout=60, encoding="utf-8"
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

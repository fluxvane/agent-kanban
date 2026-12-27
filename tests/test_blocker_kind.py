"""A structured blocker kind (#8041): settable when a task is blocked, cleared when it leaves blocked,
filterable in list, and visible in the compact shapes."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.client import cli, mcp_server
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer


class TestKindsInStep(unittest.TestCase):
    def test_the_cli_mirror_matches_core(self):
        # cli.py cannot import core at parse time (remote mode has no psycopg); its local copy of the
        # kinds must not drift from core's.
        self.assertEqual(list(cli._BLOCKER_KINDS), list(k.BLOCKER_KINDS))


def call_tool(name, args):
    sent = []
    mcp_server.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        lambda id_, result=None, error=None: sent.append((result, error)),
    )
    result, error = sent[0]
    assert error is None, error
    return result.get("isError", False), result["content"][0]["text"]


class TestBlockerKind(TempDBTestCase):
    def _blocked(self, kind="credential"):
        t = k.add_task("needs the thing")
        k.claim("W1", t["id"])
        return k.update(t["id"], "W1", status="blocked", note="waiting", blocker_kind=kind)

    def test_block_sets_the_kind(self):
        out = self._blocked()
        self.assertEqual(out["blocker_kind"], "credential")
        self.assertEqual(k.compact(out)["blocker_kind"], "credential")
        items = [k.compact_list_item(t) for t in k.list_tasks()]
        self.assertEqual(items[0]["blocker_kind"], "credential")

    def test_unblocked_tasks_pay_nothing(self):
        t = k.add_task("plain")
        self.assertNotIn("blocker_kind", k.compact(k.claim("W1", t["id"])))
        self.assertNotIn("blocker_kind", k.compact_list_item(k.list_tasks()[0]))

    def test_filter_by_kind(self):
        a = self._blocked("credential")
        self._blocked("decision")
        k.add_task("not blocked")
        got = k.list_tasks(blocker_kind="credential")
        self.assertEqual([t["id"] for t in got], [a["id"]])
        self.assertEqual(k.list_tasks(blocker_kind="infra"), [])
        with self.assertRaisesRegex(ValueError, "blocker_kind must be one of"):
            k.list_tasks(blocker_kind="typo")

    def test_leaving_blocked_clears_the_kind(self):
        out = self._blocked()
        unblocked = k.update(out["id"], "W1", status="in_progress")
        self.assertEqual(unblocked["blocker_kind"], "")
        self.assertEqual(k.list_tasks(blocker_kind="credential"), [])

    def test_kind_can_be_changed_and_cleared_while_blocked(self):
        out = self._blocked()
        self.assertEqual(k.update(out["id"], "W1", blocker_kind="external")["blocker_kind"], "external")
        self.assertEqual(k.update(out["id"], "W1", blocker_kind="")["blocker_kind"], "")
        self.assertEqual(k.get_task(out["id"])["status"], "blocked")

    def test_kind_on_a_non_blocked_task_is_refused(self):
        t = k.add_task("open work")
        k.claim("W1", t["id"])
        with self.assertRaisesRegex(ValueError, "describes a blocked task"):
            k.update(t["id"], "W1", blocker_kind="credential")
        with self.assertRaisesRegex(ValueError, "describes a blocked task"):
            k.update(t["id"], "W1", status="in_progress", blocker_kind="credential")

    def test_unknown_kind_is_refused(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        with self.assertRaisesRegex(ValueError, "blocker_kind must be one of"):
            k.update(t["id"], "W1", status="blocked", blocker_kind="bad-kid")

    def test_blocking_requires_a_kind(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        with self.assertRaisesRegex(ValueError, "blocking needs blocker_kind"):
            k.update(t["id"], "W1", status="blocked")
        self.assertEqual(k.get_task(t["id"])["status"], "claimed")

    def test_force_skips_the_kind(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        out = k.update(t["id"], "W1", status="blocked", force=True)
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(out["blocker_kind"], "")


class TestBlockerKindWeb(TempDBTestCase):
    def test_update_route_carries_the_kind(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        with WebServer() as web:
            status, _, body = web.request(
                "POST", "/api/update", {"id": t["id"], "status": "blocked", "blocker_kind": "infra"}
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["blocker_kind"], "infra")

    def test_update_route_refuses_blocking_without_a_kind(self):
        t = k.add_task("y")
        k.claim("W1", t["id"])
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/update", {"id": t["id"], "status": "blocked"})
            self.assertEqual(status, 400)
            self.assertIn("blocking needs blocker_kind", body["error"])


class TestBlockerKindSurfaces(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=120,
        )

    def test_cli_block_and_list_filter(self):
        t = k.add_task("needs a credential")
        k.claim("W1", t["id"])
        r = self._run("block", str(t["id"]), "W1", "--note", "waiting on the account", "--blocker-kind", "credential")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(k.get_task(t["id"])["blocker_kind"], "credential")
        r = self._run("list", "--blocker-kind", "credential", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([row["id"] for row in json.loads(r.stdout)], [t["id"]])
        self.assertEqual(json.loads(r.stdout)[0]["blocker_kind"], "credential")
        r = self._run("list", "--blocker-kind", "decision", "--json")
        self.assertEqual(json.loads(r.stdout), [])

    def test_mcp_block_requires_kind_unless_forced(self):
        t = k.add_task("needs a reason")
        k.claim("W1", t["id"])
        is_error, text = call_tool("kanban_update", {"id": t["id"], "agent": "W1", "status": "blocked"})
        self.assertTrue(is_error)
        self.assertIn("blocking needs blocker_kind", text)
        is_error, text = call_tool("kanban_update", {"id": t["id"], "agent": "W1", "status": "blocked", "force": True})
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text)["status"], "blocked")

    def test_cli_block_requires_kind_unless_forced(self):
        t = k.add_task("needs a reason")
        k.claim("W1", t["id"])
        r = self._run("block", str(t["id"]), "W1", "--note", "urgent")
        self.assertEqual(r.returncode, 2)
        self.assertIn("blocker-kind", r.stderr)
        r = self._run("block", str(t["id"]), "W1", "--force", "--note", "urgent")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(k.get_task(t["id"])["status"], "blocked")

    def test_cli_update_block_requires_kind(self):
        t = k.add_task("needs a reason")
        k.claim("W1", t["id"])
        r = self._run("update", str(t["id"]), "W1", "--status", "blocked")
        self.assertEqual(r.returncode, 2)
        self.assertIn("blocking needs blocker_kind", r.stderr)
        r = self._run("update", str(t["id"]), "W1", "--status", "blocked", "--force")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_mcp_update_and_list(self):
        t = k.add_task("needs a decision")
        k.claim("W1", t["id"])
        is_error, text = call_tool(
            "kanban_update",
            {"id": t["id"], "agent": "W1", "status": "blocked", "note": "owner?", "blocker_kind": "decision"},
        )
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text)["blocker_kind"], "decision")
        is_error, text = call_tool("kanban_list", {"blocker_kind": "decision"})
        self.assertFalse(is_error, text)
        self.assertEqual([row["id"] for row in json.loads(text)], [t["id"]])
        is_error, text = call_tool("kanban_list", {"blocker_kind": "infra"})
        self.assertEqual(json.loads(text), [])


class TestBulkBlockerKind(TempDBTestCase):
    def _blocked_by(self, agent):
        t = k.add_task(f"held by {agent}")
        k.claim(agent, t["id"])
        k.update(t["id"], agent, status="blocked", force=True)
        return t["id"]

    def _kind_events(self, tid):
        return [e["message"] for e in k.get_task(tid)["events"] if e["kind"] == "blocker_kind"]

    def test_mixed_cards_are_written_or_reported_one_by_one(self):
        mine, theirs = self._blocked_by("W1"), self._blocked_by("W2")
        idle = k.add_task("not blocked")["id"]
        out = k.set_blocker_kind([mine, theirs, idle, 9999], "W1", "credential")
        self.assertEqual(out["updated"], [mine])
        errors = {f["id"]: f["error"] for f in out["failed"]}
        self.assertEqual(set(errors), {theirs, idle, 9999})
        self.assertIn("is not the assignee", errors[theirs])
        self.assertIn("not found", errors[9999])
        self.assertEqual(k.get_task(mine)["blocker_kind"], "credential")
        self.assertEqual(self._kind_events(mine), ["none -> credential"])
        for tid in (theirs, idle):
            self.assertEqual(k.get_task(tid)["blocker_kind"], "")
            self.assertEqual(self._kind_events(tid), [])

    def test_orchestrator_sets_every_blocked_card(self):
        ids = [self._blocked_by("W1"), self._blocked_by("W2")]
        out = k.set_blocker_kind(ids, "MAIN", "infra")
        self.assertEqual(out, {"updated": ids, "failed": []})
        self.assertEqual([t["id"] for t in k.list_tasks(blocker_kind="infra")], ids)

    def test_a_non_blocked_card_is_refused(self):
        idle = k.add_task("not blocked")["id"]
        out = k.set_blocker_kind([idle], "MAIN", "infra")
        self.assertIn("describes a blocked task", out["failed"][0]["error"])

    def test_the_request_itself_is_validated(self):
        tid = self._blocked_by("W1")
        for ids, kind in (([tid], ""), ([tid], None), ([tid], "typo"), ([], "infra"), (["x"], "infra")):
            with self.subTest(ids=ids, kind=kind), self.assertRaises(ValueError):
                k.set_blocker_kind(ids, "MAIN", kind)

    def test_blocking_with_a_kind_keeps_the_status_event_newest(self):
        tid = k.add_task("x")["id"]
        k.claim("W1", tid)
        out = k.update(tid, "W1", status="blocked", note="why", blocker_kind="decision")
        self.assertEqual(k.compact(out)["last_event"]["kind"], "status:blocked")

    def test_inbox_rows_carry_the_reason_and_unfinished_dependencies(self):
        dep = k.add_task("first")["id"]
        t = k.add_task("second", depends_on=[dep])["id"]
        k.update(t, "OWNER", status="blocked", blocker_kind="upstream")
        (row,) = k.needs_me()["blocked"]
        self.assertEqual((row["blocker_kind"], row["blocked_by"]), ("upstream", [dep]))

    def test_web_route(self):
        tid = self._blocked_by("W1")
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/blocker-kind", {"ids": [tid, 9999], "blocker_kind": "external"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["updated"], [tid])
            self.assertEqual([f["id"] for f in body["failed"]], [9999])
            status, _, body = web.request("POST", "/api/blocker-kind", {"ids": tid, "blocker_kind": "external"})
            self.assertEqual(status, 400, body)
        self.assertEqual(k.get_task(tid)["blocker_kind"], "external")

    def test_cli_reports_refused_cards(self):
        mine, theirs = self._blocked_by("W1"), self._blocked_by("W2")
        r = subprocess.run(
            [sys.executable, "-m", "agent_kanban", "blocker-kind", "W1", "decision", str(mine), str(theirs)],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=120,
        )
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("1 updated, 1 refused", r.stdout)
        self.assertIn(f"#{theirs}: ", r.stderr)
        self.assertEqual(k.get_task(mine)["blocker_kind"], "decision")


class TestBulkBlockerKindScope(AuthzCase):
    """Per-user data scope holds card by card: a member's bulk write cannot reach another member's card."""

    def test_another_members_card_looks_missing(self):
        ids = {}
        for who in ("viewer", "editor"):
            with authz.use(self.principals[who]):
                tid = k.add_task(who, board="alpha")["id"]
                k.update(tid, "OWNER", status="blocked", force=True)
                ids[who] = tid
        with authz.use(self.principals["viewer"]):
            out = k.set_blocker_kind([ids["viewer"], ids["editor"]], "OWNER", "decision")
        self.assertEqual(out["updated"], [ids["viewer"]])
        self.assertEqual(out["failed"], [{"id": ids["editor"], "error": f"task {ids['editor']} not found"}])
        with authz.use(self.principals["editor"]):
            self.assertEqual(k.get_task(ids["editor"])["blocker_kind"], "")


if __name__ == "__main__":
    unittest.main()

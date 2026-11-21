"""Review round 2: ghost agents, stale-holder attribution, priority
validation, and redaction of env-var / JSON secret shapes."""

import os
import time
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, McpToolError, TempDBTestCase


class TestNoGhostAgents(TempDBTestCase):
    def _keys(self):
        return sorted((a["board"], a["name"]) for a in k.agents(board="*"))

    def test_new_code_heartbeat_has_no_default_ghost(self):
        os.environ["KANBAN_BOARD"] = "alpha"
        k.heartbeat("W1")
        self.assertEqual(self._keys(), [("alpha", "W1")])


class TestStaleHolderAttribution(TempDBTestCase):
    def test_active_task_on_other_board_is_not_listed(self):
        ta = k.add_task("held on a", board="a")
        tb = k.add_task("held on b", board="b")
        k.claim("W1", ta["id"])
        # W1 went quiet on board a an hour ago...
        with k._session(write=True) as c:
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1' AND board='a'", (time.time() - 3600,))
        # ...and is now actively working on board b.
        k.claim("W1", tb["id"])
        k.heartbeat("W1", tb["id"], note="busy on b")

        holders = k.needs_me(board="*")["stale_holders"]
        listed = {t["id"] for h in holders for t in h["tasks"]}
        self.assertNotIn(tb["id"], listed)
        self.assertIn(ta["id"], listed)
        self.assertEqual([(h["agent"], h["board"]) for h in holders], [("W1", "a")])
        self.assertEqual(k.needs_me(board="b")["stale_holders"], [])


class TestPriorityValidation(TempDBTestCase):
    def test_update_rejects_non_integer_priority(self):
        t = k.add_task("p")
        for bad in ("abc", 1.5, True, None.__class__):
            with self.assertRaises(ValueError, msg=repr(bad)):
                k.update(t["id"], "OWNER", priority=bad)
        self.assertEqual(k.get_task(t["id"])["priority"], 2)

    def test_add_rejects_non_integer_priority(self):
        with self.assertRaises(ValueError):
            k.add_task("p", priority="high")
        self.assertEqual(k.list_tasks(include_closed=True), [])

    def test_integer_like_values_are_normalised(self):
        t = k.add_task("p", priority="1")
        self.assertEqual(t["priority"], 1)
        t = k.update(t["id"], "OWNER", priority=3.0)
        self.assertEqual(t["priority"], 3)
        self.assertIsInstance(t["priority"], int)

    def test_mcp_add_rejects_string_priority(self):
        # kanban_add is the only MCP tool that takes a priority
        with McpClient(self.dbpath) as mcp:
            with self.assertRaises(McpToolError):
                mcp.tool("kanban_add", title="p", priority="abc")
            self.assertEqual(mcp.tool("kanban_list", include_closed=True), [])


class TestRedactionEnvAndJson(unittest.TestCase):
    def assertRedacted(self, text, secret):
        clean, hit = k.redact(text)
        self.assertTrue(hit, text)
        self.assertNotIn(secret, clean)

    def test_env_var_names_with_prefixes(self):
        pw = "hunter" + "2hunter2"
        self.assertRedacted(f"DB_PASSWORD={pw}", pw)
        self.assertRedacted(f"export PGPASSWORD={pw}", pw)
        aws = "wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY"
        self.assertRedacted(f"AWS_SECRET_ACCESS_KEY={aws}", aws)
        tok = "abcdefgh" + "ijklmnop1234"
        self.assertRedacted(f"GITLAB_TOKEN={tok}", tok)

    def test_json_shapes(self):
        pw = "hunter" + "2hunter2"
        self.assertRedacted('{"password": "' + pw + '", "user": "app"}', pw)
        key = "abcdefghij" + "klmnopqrstu"
        self.assertRedacted('{"api_key": "' + key + '"}', key)

    def test_negatives_unchanged(self):
        for text in (
            "password reset flow is broken",
            "the token type is opaque",
            "TOKEN_TTL=3600",
            "see the secret santa doc",
            "cd to the pwd and run make",
        ):
            clean, hit = k.redact(text)
            self.assertFalse(hit, text)
            self.assertEqual(clean, text)


class TestRound3(TempDBTestCase):
    def test_negative_events_limit_is_clamped(self):
        t = k.add_task("e")
        for i in range(40):
            k.update(t["id"], "OWNER", note=f"n{i}")
        self.assertEqual(len(k.get_task(t["id"], events_limit=-1)["events"]), 1)
        self.assertEqual(len(k.get_task(t["id"], events_limit=0)["events"]), 1)
        self.assertEqual(len(k.get_task(t["id"])["events"]), 30)

    def test_mcp_negative_events_limit(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="e")
            for i in range(5):
                mcp.tool("kanban_update", id=t["id"], agent="MAIN", note=f"n{i}")
            got = mcp.tool("kanban_get", id=t["id"], events_limit=-1)
            self.assertEqual(len(got["events"]), 1)

    def test_mr_with_comma_is_split_consistently(self):
        t = k.add_task("m")
        k.update(t["id"], "OWNER", mr="repo!1,repo!2")
        k.update(t["id"], "OWNER", mr="repo!2")
        got = k.get_task(t["id"])
        self.assertEqual(got["mrs"], "repo!1,repo!2")
        self.assertEqual([x["ref"] for x in got["links"]], ["repo!1", "repo!2"])


if __name__ == "__main__":
    unittest.main()

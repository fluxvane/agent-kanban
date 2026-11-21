"""import a Jira issue into a mapped board as one anchor task (`single` or `parent`)."""

from agent_kanban import core as k
from agent_kanban.core import jira as jira_core
from tests.helpers import WebServer
from tests.jira_fakes import CLOUD, OTHER_CLOUD, SITE, JiraFixture, fake_token

URL = SITE + "/browse/PROJ-1"


class TestJiraImport(JiraFixture):
    def setUp(self):
        super().setUp()
        self.map_board("alpha")
        for u in self.users.values():
            self.add_account_row(u["id"])

    def imp(self, who="editor", *args, **kw):
        return self.run_as(who, lambda: k.jira_import("alpha", *args, **kw))

    def sync_rows(self, tid=None):
        if tid is None:
            return self.sql("SELECT * FROM jira_sync ORDER BY task_id")
        return self.sql("SELECT * FROM jira_sync WHERE task_id=%s", (tid,))

    def test_creates_one_task_with_link_and_sync_row(self):
        outcome, out = self.imp("editor", "PROJ-1")
        self.assertEqual(outcome, "ok", out)
        self.assertEqual(
            {x: out[x] for x in ("created", "issue_key", "mode", "board", "url")},
            {"created": True, "issue_key": "PROJ-1", "mode": "single", "board": "alpha", "url": URL},
        )
        with self.as_system():
            t = k.get_task(out["id"])
        self.assertEqual(t["title"], "PROJ-1 Fix the login page")
        self.assertEqual((t["board"], t["lane"], t["status"]), ("alpha", "worker", "todo"))
        self.assertTrue(t["description"].startswith("Steps:\n1. open /login"))
        self.assertIn(f"Source: Jira PROJ-1 {URL}", t["description"])
        self.assertEqual([(x["kind"], x["label"], x["url"]) for x in t["links"]], [("jira", "PROJ-1", URL)])
        kinds = [e["kind"] for e in t["events"]]
        self.assertIn("jira:imported", kinds)
        rows = self.sync_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["task_id"], row["issue_key"], row["mode"], row["state"], row["imported_by"]),
            (out["id"], "PROJ-1", "single", "idle", self.users["editor"]["id"]),
        )
        self.assertIsNone(row["pending"])
        editor = self.users["editor"]["id"]
        self.assertEqual(self.jira.calls, [("issue", fake_token(editor), CLOUD, "PROJ-1")])
        self.assertNotIn("transition", self.jira.names(), "an import never writes to Jira")

    def test_second_import_returns_the_same_task(self):
        first = self.imp("editor", "PROJ-1")[1]
        outcome, again = self.imp("admin", "proj-1")  # case-insensitive input
        self.assertEqual(outcome, "ok", again)
        self.assertEqual((again["id"], again["created"]), (first["id"], False))
        self.assertEqual(len(self.sync_rows()), 1)
        self.assertEqual(self.jira.names(), ["issue"], "the second import needs no Jira call")

    def test_parent_mode_then_children_by_parent_id(self):
        outcome, out = self.imp("editor", "PROJ-1", mode="parent", lane="owner")
        self.assertEqual(outcome, "ok", out)
        self.assertEqual(self.sync_rows(out["id"])[0]["mode"], "parent")
        with self.as_system():
            self.assertEqual(k.get_task(out["id"])["lane"], "owner")
            child = k.add_task("child work", board="alpha", parent_id=out["id"])
        self.assertEqual(self.sync_rows(child["id"]), [], "children never get a jira_sync row")

    def test_key_from_another_project_is_rejected(self):
        outcome, msg = self.imp("editor", "OTHER-5")
        self.assertEqual(outcome, "error")
        self.assertIn("wrong_project", msg)
        self.assertEqual(self.jira.calls, [])

    def test_moved_issue_outside_the_project_is_rejected(self):
        self.jira.issues["PROJ-1"]["key"] = "ELSE-9"
        outcome, msg = self.imp("editor", "PROJ-1")
        self.assertEqual(outcome, "error")
        self.assertIn("wrong_project", msg)
        self.assertEqual(self.sync_rows(), [])

    def test_site_mismatch(self):
        self.clouds[self.users["editor"]["id"]] = OTHER_CLOUD
        outcome, msg = self.imp("editor", "PROJ-1")
        self.assertEqual(outcome, "error")
        self.assertTrue(msg.startswith("site_mismatch"), msg)
        self.assertEqual(self.jira.calls, [])

    def test_secrets_in_jira_text_are_redacted(self):
        secret = "gh" + "p_" + "a" * 36
        self.jira.issues["PROJ-1"]["summary"] = f"leaked {secret}"
        self.jira.issues["PROJ-1"]["description"] = f"token is {secret} ok"
        outcome, out = self.imp("editor", "PROJ-1")
        self.assertEqual(outcome, "ok", out)
        with self.as_system():
            t = k.get_task(out["id"])
        self.assertNotIn(secret, t["title"])
        self.assertNotIn(secret, t["description"])
        self.assertIn("[REDACTED:github_token]", t["description"])
        self.assertIn("redacted", [e["kind"] for e in t["events"]])

    def test_huge_description_is_capped(self):
        self.jira.issues["PROJ-1"]["description"] = "x" * (jira_core.MAX_DESCRIPTION_CHARS + 500)
        out = self.imp("editor", "PROJ-1")[1]
        with self.as_system():
            desc = k.get_task(out["id"])["description"]
        self.assertLess(len(desc), jira_core.MAX_DESCRIPTION_CHARS + 200)
        self.assertIn("[truncated]", desc)

    def test_bad_input_and_preconditions(self):
        cases = {
            "bad key": (("PROJ 1",), {}, "issue key"),
            "bad mode": (("PROJ-1",), {"mode": "epic"}, "mode must be"),
            "unknown lane": (("PROJ-1",), {"lane": "qa"}, "not a lane"),
        }
        for name, (args, kw, needle) in cases.items():
            with self.subTest(name):
                outcome, msg = self.imp("editor", *args, **kw)
                self.assertEqual(outcome, "error", msg)
                self.assertIn(needle, msg)
        self.assertEqual(self.sync_rows(), [])
        outcome, msg = self.run_as("editor", lambda: k.jira_import("beta", "PROJ-1"))
        self.assertEqual(outcome, "error")
        self.assertIn("not_mapped", msg)
        self.assertEqual(self.run_as("disabled", lambda: k.jira_import("alpha", "PROJ-1"))[0], "hidden")
        self.assertEqual(self.run_as("anonymous", lambda: k.jira_import("alpha", "PROJ-1"))[0], "auth")
        self.connected.discard(self.users["editor"]["id"])
        self.assertIn("not_connected", self.imp("editor", "PROJ-1")[1])

    def test_missing_issue_is_a_fixed_error(self):
        outcome, msg = self.imp("editor", "PROJ-404")
        self.assertEqual(outcome, "error")
        self.assertTrue(msg.startswith("http_404"), msg)

    def test_account_without_site_url_imports_without_a_link(self):
        self.add_account_row(self.users["editor"]["id"], site_url="")
        outcome, out = self.imp("editor", "PROJ-1")
        self.assertEqual(outcome, "ok", out)
        self.assertIsNone(out["url"])
        with self.as_system():
            t = k.get_task(out["id"])
        self.assertEqual(t["links"], [])
        self.assertIn("Source: Jira PROJ-1", t["description"])


class TestJiraImportRoute(JiraFixture):
    def setUp(self):
        super().setUp()
        self.map_board("alpha")
        self.add_account_row(self.users["editor"]["id"])
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def post(self, board, body, who="editor"):
        status, _, out = self.web.request(
            "POST", f"/api/boards/{board}/jira/import", body=body, headers={"Cookie": self.cookies[who]}
        )
        return status, out

    def test_route(self):
        status, out = self.post("alpha", {"key": "PROJ-1", "mode": "parent"})
        self.assertEqual((status, out["created"], out["mode"]), (200, True, "parent"), out)
        status, again = self.post("alpha", {"key": "PROJ-1"})
        self.assertEqual((status, again["id"], again["created"]), (200, out["id"], False))
        self.assertEqual(self.post("alpha", {})[0], 400)
        status, err = self.post("alpha", {"key": "OTHER-1"})
        self.assertEqual((status, err["code"]), (400, "wrong_project"))
        self.assertEqual(self.post("no-such-board", {"key": "PROJ-1"})[0], 404)
        self.jira_on = False
        self.assertEqual(self.post("alpha", {"key": "PROJ-1"})[0], 404)

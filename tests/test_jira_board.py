"""a board admin connects a board to a Jira project and maps kanban statuses; anyone can read it.
Core, the web routes, the RPC surface and the CLI in remote mode, against a fake Atlassian client."""

import json
import os
import subprocess
import sys
import tempfile

from agent_kanban import core as k
from agent_kanban.auth import authz, tokens
from agent_kanban.core import jira as jira_core
from agent_kanban.server import rpc
from tests.helpers import HANG_GUARD_SECS, WebServer
from tests.jira_fakes import CLOUD, OTHER_CLOUD, FakeJiraError, JiraFixture, fake_token

NO_PSYCOPG = (
    "import sys; sys.modules['psycopg']=None; sys.modules['psycopg_pool']=None; "
    "from agent_kanban.client.cli import main; main(sys.argv[1:])"
)
DB_VARS = ("KANBAN_DATABASE_URL", "KANBAN_TEST_DATABASE_URL", "KANBAN_URL", "KANBAN_TOKEN", "KANBAN_AUTH")
GOOD_MAP = {"done": "31", "cancelled": {"id": "41", "name": "ignored"}}


class TestJiraBoardCore(JiraFixture):
    def board_row(self, board="alpha"):
        rows = self.sql("SELECT * FROM board_jira WHERE board=%s", (board,))
        return rows[0] if rows else None

    def test_admin_sets_reads_and_removes_the_mapping(self):
        admin = self.users["admin"]["id"]
        self.clouds[admin] = OTHER_CLOUD
        outcome, out = self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))
        self.assertEqual(outcome, "ok", out)
        self.assertTrue(out["connected"])
        self.assertEqual(out["project_key"], "PROJ")
        self.assertEqual(
            out["status_map"], {"done": {"id": "31", "name": "Done"}, "cancelled": {"id": "41", "name": "Won't Do"}}
        )
        self.assertEqual(out["cloud_id"], OTHER_CLOUD, "the site is the admin's own account's")
        self.assertTrue(out["comment_on_done"])
        row = self.board_row()
        self.assertEqual((row["connected_by"], row["cloud_id"]), (admin, OTHER_CLOUD))
        # every Jira call used the admin's own token
        self.assertEqual({c[1] for c in self.jira.calls}, {fake_token(admin)})
        self.assertEqual(self.token_calls, [admin])

        outcome, seen = self.run_as("viewer", lambda: k.jira_board("alpha"))
        self.assertEqual(outcome, "ok", seen)
        self.assertEqual(seen["status_map"], out["status_map"])

        outcome, gone = self.run_as("admin", lambda: k.jira_board_remove("alpha"))
        self.assertEqual((outcome, gone), ("ok", {"board": "alpha", "removed": True}))
        self.assertIsNone(self.board_row())
        self.assertFalse(self.run_as("viewer", lambda: k.jira_board("alpha"))[1]["connected"])
        self.assertFalse(self.run_as("admin", lambda: k.jira_board_remove("alpha"))[1]["removed"])

    def test_setting_again_replaces_the_mapping_and_comment_flag(self):
        self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", {"done": "31"}))
        outcome, out = self.run_as(
            "admin", lambda: k.jira_board_set("alpha", "PROJ", {"done": "31", "review": "21"}, comment_on_done=False)
        )
        self.assertEqual(outcome, "ok", out)
        self.assertEqual(set(out["status_map"]), {"done", "review"})
        self.assertFalse(out["comment_on_done"])
        self.assertEqual(len(self.sql("SELECT 1 FROM board_jira")), 1)

    def test_invalid_maps_are_rejected_and_nothing_is_written(self):
        cases = {
            "done missing": ("PROJ", {"cancelled": "41"}, "required"),
            "unknown kanban status": ("PROJ", {"done": "31", "todo": "10"}, "status_map keys"),
            "not an object": ("PROJ", ["31"], "status_map must be an object"),
            "bad id shape": ("PROJ", {"done": "31; drop"}, "Jira status id"),
            "id not in the project": ("PROJ", {"done": "99"}, "unknown_status"),
            "project not visible": ("OTHER", {"done": "31"}, "project_not_visible"),
            "bad project key": ("proj", {"done": "31"}, "project key"),
        }
        for name, (project, status_map, needle) in cases.items():
            with self.subTest(name):
                outcome, msg = self.run_as("admin", lambda: k.jira_board_set("alpha", project, status_map))
                self.assertEqual(outcome, "error", msg)
                self.assertIn(needle, msg)
        self.assertIsNone(self.board_row())
        outcome, msg = self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP, comment_on_done="no"))
        self.assertEqual(outcome, "error", msg)

    def test_who_may_write(self):
        self.assertEqual(self.run_as("disabled", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))[0], "hidden")
        self.assertEqual(self.run_as("disabled", lambda: k.jira_board("alpha"))[0], "hidden")
        self.assertEqual(self.run_as("disabled", lambda: k.jira_board_remove("alpha"))[0], "hidden")
        self.assertEqual(self.run_as("anonymous", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))[0], "auth")
        self.assertEqual(self.run_as("admin", lambda: k.jira_board("no-such-board"))[0], "hidden")
        self.assertEqual(self.run_as("admin", lambda: k.jira_board_set("no-such-board", "PROJ", GOOD_MAP))[0], "hidden")
        self.assertEqual(self.run_as("admin", lambda: k.jira_board("*"))[0], "error")
        self.assertEqual(self.jira.calls, [], "no Jira call before the authorization checks pass")

    def test_needs_the_callers_own_connected_account(self):
        self.connected.discard(self.users["admin"]["id"])
        outcome, msg = self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))
        self.assertEqual(outcome, "error")
        self.assertIn("not_connected", msg)
        with self.as_system():
            with self.assertRaises(jira_core.JiraProblem) as cm:
                k.jira_projects()
        self.assertEqual(cm.exception.code, "no_user")
        self.assertEqual(self.jira.calls, [])

    def test_projects_and_statuses_use_the_callers_token(self):
        editor = self.users["editor"]["id"]
        outcome, projects = self.run_as("editor", k.jira_projects)
        self.assertEqual((outcome, projects), ("ok", self.jira.project_list))
        outcome, msg = self.run_as("editor", lambda: k.jira_statuses("alpha"))
        self.assertEqual(outcome, "error", "no project given and the board is not connected")
        self.assertIn("not connected", msg)
        outcome, out = self.run_as("editor", lambda: k.jira_statuses("alpha", "PROJ"))
        self.assertEqual(outcome, "ok", out)
        self.assertEqual((out["project_key"], out["statuses"]), ("PROJ", self.jira.status_list))
        self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))
        self.assertEqual(self.run_as("editor", lambda: k.jira_statuses("alpha"))[1]["project_key"], "PROJ")
        self.assertEqual(self.jira.calls[0], ("projects", fake_token(editor), CLOUD))

    def test_jira_errors_carry_only_the_fixed_code(self):
        self.jira.fail["projects"] = FakeJiraError("http_503")
        with authz.use(self.principals["admin"]):
            with self.assertRaises(jira_core.JiraProblem) as cm:
                k.jira_projects()
        self.assertEqual(cm.exception.code, "http_503")
        self.assertNotIn("at_", str(cm.exception))
        self.jira.fail["projects"] = FakeJiraError("weird code with <html>")
        with authz.use(self.principals["admin"]):
            with self.assertRaises(jira_core.JiraProblem) as cm:
                k.jira_projects()
        self.assertEqual(cm.exception.code, "error")

    def test_jira_off_refuses_jira_calls(self):
        self.jira_on = False
        outcome, msg = self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))
        self.assertEqual(outcome, "error")
        self.assertIn("jira_off", msg)
        self.assertFalse(self.run_as("admin", lambda: k.jira_board("alpha"))[1]["enabled"])

    def test_rename_board_keeps_the_mapping(self):
        self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", GOOD_MAP))
        with self.as_system():
            from agent_kanban.core import boards

            boards.rename_board("alpha", "alpha2", "OWNER")
        self.assertEqual(self.run_as("admin", lambda: k.jira_board("alpha2"))[1]["project_key"], "PROJ")

    def test_rpc_whitelist_has_the_mapping_calls(self):
        for name in ("jira_board", "jira_projects", "jira_statuses", "jira_board_set", "jira_board_remove"):
            self.assertIn(name, rpc.WHITELIST)
            self.assertTrue(callable(getattr(k, name)))


class TestJiraBoardRoutes(JiraFixture):
    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def call(self, method, path, who="admin", body=None):
        headers = {}
        if who in self.cookies:
            headers["Cookie"] = self.cookies[who]
        elif who in self.bearers:
            headers["Authorization"] = f"Bearer {self.bearers[who]}"
        status, _, out = self.web.request(method, path, body=body, headers=headers)
        return status, out

    def test_put_get_delete_roundtrip(self):
        status, out = self.call("PUT", "/api/boards/alpha/jira", body={"project_key": "PROJ", "status_map": GOOD_MAP})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["status_map"]["done"], {"id": "31", "name": "Done"})
        status, out = self.call("GET", "/api/boards/alpha/jira", who="viewer")
        self.assertEqual((status, out["project_key"]), (200, "PROJ"))
        status, out = self.call("GET", "/api/boards/alpha/jira/statuses", who="viewer")
        self.assertEqual((status, out["project_key"]), (200, "PROJ"))
        status, out = self.call("GET", "/api/boards/alpha/jira/statuses?project_key=PROJ", who="viewer")
        self.assertEqual(status, 200, out)
        status, out = self.call("GET", "/api/jira/projects", who="editor")
        self.assertEqual((status, out), (200, self.jira.project_list))
        status, out = self.call("DELETE", "/api/boards/alpha/jira")
        self.assertEqual((status, out["removed"]), (200, True))
        self.assertFalse(self.call("GET", "/api/boards/alpha/jira")[1]["connected"])

    def test_errors(self):
        status, out = self.call("PUT", "/api/boards/alpha/jira", body={"project_key": "PROJ", "status_map": {}})
        self.assertEqual(status, 400)
        self.assertIn("required", out["error"])
        status, out = self.call(
            "PUT", "/api/boards/alpha/jira", body={"project_key": "PROJ", "status_map": {"done": "99"}}
        )
        self.assertEqual((status, out["code"]), (400, "unknown_status"))
        self.assertEqual(self.call("PUT", "/api/boards/alpha/jira", body={"status_map": GOOD_MAP})[0], 400)
        self.assertEqual(self.call("GET", "/api/boards/no-such/jira")[0], 404)
        self.assertEqual(
            self.call("PUT", "/api/boards/no-such/jira", body={"project_key": "PROJ", "status_map": GOOD_MAP})[0], 404
        )
        self.assertEqual(self.call("GET", "/api/boards/alpha/jira", who="ghost")[0], 401)
        self.assertEqual(self.call("GET", "/api/boards/alpha/jira", who=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/boards/alpha/jira", body={})[0], 405)

    def test_a_token_can_map_through_the_web_api(self):
        status, out = self.call(
            "PUT", "/api/boards/alpha/jira", who="otoken", body={"project_key": "PROJ", "status_map": GOOD_MAP}
        )
        self.assertEqual(status, 200, out)
        self.assertEqual(out["connected_by"], self.users["admin"]["id"])

    def test_jira_off_is_404_everywhere(self):
        self.jira_on = False
        for method, path in (
            ("GET", "/api/jira/projects"),
            ("GET", "/api/boards/alpha/jira"),
            ("GET", "/api/boards/alpha/jira/statuses"),
            ("PUT", "/api/boards/alpha/jira"),
            ("DELETE", "/api/boards/alpha/jira"),
        ):
            with self.subTest(route=f"{method} {path}"):
                body = {"project_key": "PROJ", "status_map": GOOD_MAP} if method == "PUT" else None
                self.assertEqual(self.call(method, path, body=body)[0], 404)


class TestJiraBoardCliRemote(JiraFixture):
    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.url = f"http://127.0.0.1:{self.web.port}"
        self.home = tempfile.mkdtemp(prefix="ak_home_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        raw, _ = tokens.create(self.users["admin"]["id"], "cli", role="orchestrator")
        self.token = raw

    def cli(self, *args):
        env = {k_: v for k_, v in os.environ.items() if k_ not in DB_VARS}
        env.update(KANBAN_HOME=self.home, KANBAN_BOARD="alpha", KANBAN_URL=self.url, KANBAN_TOKEN=self.token)
        return subprocess.run(
            [sys.executable, "-c", NO_PSYCOPG, *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=HANG_GUARD_SECS,
        )

    def test_cli_roundtrip_in_remote_mode(self):
        r = self.cli("jira", "projects")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PROJ", r.stdout)
        r = self.cli("jira", "statuses", "--project", "PROJ", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["statuses"], self.jira.status_list)
        r = self.cli("jira", "map", "--done", "31")
        self.assertNotEqual(r.returncode, 0, "no project yet and none given")
        self.assertIn("--project", r.stderr)
        r = self.cli("jira", "map", "--project", "PROJ", "--done", "31", "--review", "21", "--no-comment")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Jira project PROJ", r.stdout)
        r = self.cli("jira", "status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(set(out["status_map"]), {"done", "review"})
        self.assertFalse(out["comment_on_done"])
        r = self.cli("jira", "map", "--done", "41")  # keeps the board's project
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sql("SELECT project_key FROM board_jira WHERE board='alpha'")[0]["project_key"], "PROJ")
        r = self.cli("jira", "map", "--done", "99")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown_status", r.stderr)
        r = self.cli("jira", "unmap")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ok"), r.stderr)
        r = self.cli("jira", "status")
        self.assertIn("not connected", r.stdout)

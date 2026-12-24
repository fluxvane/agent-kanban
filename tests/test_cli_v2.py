"""global --db/--board/--json, context, board commands, --link, --version."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban.storage import db as _db
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, create_schema, drop_schema


class TestCliV2(TempDBTestCase):
    def _run(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath, **(env or {})},
        )

    def test_version(self):
        r = self._run("--version")
        self.assertEqual(r.returncode, 0)
        self.assertRegex(r.stdout.strip(), r"^agent-kanban \d+\.\d+\.\d+")

    def test_context_json(self):
        r = self._run("context", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        ctx = json.loads(r.stdout)
        self.assertIn("board", ctx)
        self.assertIn("schema_version", ctx)

    def test_migrate_command(self):
        # setUp made an empty schema: the first migrate creates it (0 -> N), the next finds it current.
        r = self._run("migrate")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"schema_version 0 -> {_db.LATEST_SCHEMA}", r.stdout)
        r = self._run("migrate", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["before"], out["after"]), (_db.LATEST_SCHEMA, _db.LATEST_SCHEMA))
        self.assertIn("already", self._run("migrate").stdout)

    def test_migrate_creates_schema_in_empty_database(self):
        import psycopg

        name, url = create_schema()
        self.addCleanup(drop_schema, name)
        with psycopg.connect(url, autocommit=True) as c:
            self.assertIsNone(c.execute("SELECT to_regclass('tasks')::text").fetchone()[0])
        r = self._run("migrate", env={"KANBAN_DATABASE_URL": url})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"schema_version 0 -> {_db.LATEST_SCHEMA}", r.stdout)
        self.assertNotIn(url, r.stdout)
        with psycopg.connect(url, autocommit=True) as c:
            self.assertEqual(c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0], _db.LATEST_SCHEMA)

    def test_db_flag_equivalent_to_env(self):
        name, other = create_schema()
        self.addCleanup(drop_schema, name)
        r1 = self._run("--db", other, "add", "t1")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._run("--db", other, "list")
        r3 = self._run("list", env={"KANBAN_DATABASE_URL": other})
        self.assertEqual(r2.stdout, r3.stdout)
        self.assertIn("t1", r2.stdout)
        self.assertNotIn("t1", self._run("list").stdout)  # the default (env) database is untouched

    def test_board_flag_position(self):
        self._run("add", "in beta", "--board", "beta")
        r1 = self._run("list", "--board", "beta")
        r2 = self._run("--board", "beta", "list")
        self.assertEqual(r1.stdout, r2.stdout)
        self.assertIn("in beta", r1.stdout)

    def test_board_add_lane_then_add(self):
        r = self._run("board", "add-lane", "default", "qa")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("add", "t", "--lane", "qa")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("created #", r.stdout)

    def test_list_star_prefix(self):
        self._run("add", "a1", "--board", "alpha")
        r = self._run("list", "--board", "*")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"#\d+\s+\[alpha\]")

    def test_json_flags(self):
        self._run("add", "j1")
        for args in (("list", "--json"), ("show", "1", "--json"), ("agents", "--json"), ("board", "list", "--json")):
            r = self._run(*args)
            self.assertEqual(r.returncode, 0, f"{args}: {r.stderr}")
            json.loads(r.stdout)
        r = self._run("board", "show", "default", "--json")
        self.assertEqual(json.loads(r.stdout)["name"], "default")

    def test_update_link_flag(self):
        self._run("add", "t")
        r = self._run("update", "1", "MAIN", "--link", "https://docs.example.com/x")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("show", "1", "--full")
        self.assertIn("docs.example.com", r.stdout)

    def test_board_rename(self):
        self._run("add", "t")
        r = self._run("board", "rename", "default", "renamed")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("board", "list", "--json")
        self.assertEqual([b["name"] for b in json.loads(r.stdout)], ["renamed"])

    def test_board_set_description(self):
        r = self._run("board", "set-description", "default", "What this board is for.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ok")
        r = self._run("board", "show", "default", "--json")
        self.assertEqual(json.loads(r.stdout)["description"], "What this board is for.")
        r = self._run("board", "set-description", "default", "--clear")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("board", "show", "default", "--json")
        self.assertEqual(json.loads(r.stdout)["description"], "")

    def test_board_set_description_errors(self):
        for args in (
            ("board", "set-description", "default"),  # neither text nor --clear
            ("board", "set-description", "default", "x", "--clear"),  # both
            ("board", "set-description", "no-such-board", "x"),
        ):
            r = self._run(*args)
            self.assertNotEqual(r.returncode, 0, args)

    def test_mcp_accepts_global_flags(self):
        # `mcp` must take the same global flags as every other subcommand.
        # stdin is closed immediately so the stdio loop exits at once.
        name, other = create_schema()
        self.addCleanup(drop_schema, name)
        r = subprocess.run(
            [sys.executable, "-m", "agent_kanban", "mcp", "--db", other],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=HANG_GUARD_SECS,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("unrecognized arguments", r.stderr)
        self.assertIn(_db.describe(other), r.stderr)  # banner reports the database
        self.assertNotIn(other, r.stderr)  # ...but never the full connection string

    def test_no_database_url_errors_rc2(self):
        # No URL from env, flag or config.toml -> clean 'error:' + rc 2, no traceback.
        home = os.path.join(self._tmpdir, "empty-home")
        os.makedirs(home)
        env = {k: v for k, v in os.environ.items() if k != "KANBAN_DATABASE_URL"}
        env["KANBAN_HOME"] = home
        for args in (("list",), ("migrate",)):
            r = subprocess.run([sys.executable, "-m", "agent_kanban", *args], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 2, (args, r.stderr))
            self.assertTrue(r.stderr.startswith("error:"), r.stderr)
            self.assertIn("KANBAN_DATABASE_URL", r.stderr)
            self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()

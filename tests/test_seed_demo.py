"""seed_demo.py guards: it seeds a throwaway Postgres only.

The script must refuse to run without KANBAN_DATABASE_URL and against a non-loopback host (unless
explicitly forced), must never print the password, and must seed an empty schema it created itself.
"""

import os
import secrets
import subprocess
import sys
import unittest
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tests.helpers import TempDBTestCase, test_database_url

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "seed_demo.py"
FAKE_URL = "postgresql://demo:s3cret-pw@db.example.com:5432/prod"


class TestSeedDemoGuard(unittest.TestCase):
    def _run(self, *args, url=None, home=None):
        env = {k: v for k, v in os.environ.items() if k != "KANBAN_DATABASE_URL"}
        if url:
            env["KANBAN_DATABASE_URL"] = url
        if home:
            env["KANBAN_HOME"] = home
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
            timeout=120,
        )

    def test_refuses_without_database_url(self):
        r = self._run()
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing", r.stdout)
        self.assertIn("KANBAN_DATABASE_URL", r.stdout)

    def test_refuses_non_loopback_host_and_never_connects(self):
        # db.example.com does not resolve: reaching the connect step would raise, not return 2.
        r = self._run("--schema", "demo_x", url=FAKE_URL)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("refusing", r.stdout)
        self.assertNotIn("s3cret-pw", r.stdout + r.stderr)

    def test_refuses_invalid_schema_name(self):
        r = self._run("--schema", 'x"; DROP SCHEMA public; --', url="postgresql://u:p@127.0.0.1/x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("invalid schema", r.stdout)


class TestSeedDemoSeeds(TempDBTestCase):
    def _run(self, *args, url):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": url, "KANBAN_HOME": os.path.join(self._tmpdir, "seedhome")},
            timeout=120,
        )

    def _tasks(self, url):
        with psycopg.connect(url, autocommit=True) as c:
            return c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    def test_seeds_the_given_empty_schema(self):
        r = self._run(url=self.dbpath)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("seeded", r.stdout)
        self.assertGreater(self._tasks(self.dbpath), 0)

    def test_schema_flag_creates_schema_and_hides_password(self):
        base = test_database_url()
        name = f"seed_{secrets.token_hex(4)}"
        try:
            r = self._run("--schema", name, url=base)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            password = conninfo_to_dict(base).get("password")
            if password:
                self.assertNotIn(password, r.stdout + r.stderr)
            self.assertIn(f"search_path={name}", r.stdout)
            self.assertGreater(self._tasks(make_conninfo(base, options=f"-c search_path={name}")), 0)
            # an existing schema is never reused or dropped
            again = self._run("--schema", name, url=base)
            self.assertNotEqual(again.returncode, 0)
        finally:
            with psycopg.connect(base, autocommit=True) as c:
                c.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


if __name__ == "__main__":
    unittest.main()

"""Database layer: configuration errors, schema bootstrap/migrations, sessions, round-trip budgets, reap throttle."""

import os
import tempfile
import threading
import unittest
from unittest import mock

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.storage import db
from tests import helpers
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase


class TestConfiguration(unittest.TestCase):
    def test_missing_url_names_the_variable(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"KANBAN_HOME": home}):
            os.environ.pop("KANBAN_DATABASE_URL", None)
            self.assertIsNone(config.database_url())
            with self.assertRaises(db.DatabaseConfigError) as cm:
                db.url()
        self.assertIsInstance(cm.exception, ValueError, "CLI prints ValueError as `error: ...`")
        self.assertIn("KANBAN_DATABASE_URL", str(cm.exception))

    def test_env_beats_config_toml(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"KANBAN_HOME": home}):
            with open(os.path.join(home, "config.toml"), "w") as f:
                f.write('[storage]\ndatabase_url = "postgresql://toml-host/tomldb"\n')
            os.environ.pop("KANBAN_DATABASE_URL", None)
            self.assertEqual(config.database_url(), "postgresql://toml-host/tomldb")
            os.environ["KANBAN_DATABASE_URL"] = "postgresql://env-host/envdb"
            self.assertEqual(config.database_url(), "postgresql://env-host/envdb")

    def test_describe_never_leaks_credentials(self):
        secret = "s3" + "cr3t"
        shown = db.describe(f"postgresql://alice:{secret}@db.example:6543/board?options=-csearch_path%3Dx")
        self.assertEqual(shown, "postgresql://db.example:6543/board")
        self.assertNotIn(secret, shown)
        self.assertNotIn("alice", shown)
        shown = db.describe(f"host=db.example port=6543 dbname=board user=alice password={secret}")
        self.assertEqual(shown, "postgresql://db.example:6543/board")


class TestSchema(TempDBTestCase):
    def rows(self, sql, args=None):
        with k._session(write=False) as c:
            return [dict(r) for r in c.execute(sql, args, last=True)]

    def test_empty_database_gets_schema_and_version(self):
        k.list_tasks()  # first use creates the schema
        self.assertEqual(self.rows("SELECT MAX(version) AS v FROM schema_version")[0]["v"], db.LATEST_SCHEMA)
        tables = {
            r["table_name"]
            for r in self.rows("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()")
        }
        self.assertEqual(
            tables,
            {
                "schema_version",
                "user_activity",
                "boards",
                "docs",
                "doc_revisions",
                "doc_tasks",
                "releases",
                "release_tasks",
                "tasks",
                "events",
                "presence",
                "ops",
                "mr_state",
                "task_deps",
                "task_archive",
                "users",
                "auth_identities",
                "sessions",
                "api_tokens",
                "board_members",
                "auth_flows",
                "webhook_deliveries",
                "oauth_clients",
                "oauth_requests",
                "oauth_codes",
                "oauth_grants",
                "oauth_refresh_used",
                "runtime_state",
                "repos",
                "board_repos",
                "repo_mrs",
                "repo_checks",
                "connect_grants",
            },
        )
        cols = {
            r["column_name"]
            for r in self.rows(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
                "AND table_name='tasks'"
            )
        }
        self.assertNotIn("mrs", cols, "the legacy CSV column is gone; links is the single source")
        self.assertTrue({"links", "paths", "parent_id", "board", "reaped_at"} <= cols)

    def test_ids_are_identity_columns(self):
        rows = self.rows(
            "SELECT table_name, is_identity, identity_generation FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND column_name='id' AND table_name IN ('tasks','events')"
        )
        self.assertEqual(
            {(r["table_name"], r["identity_generation"]) for r in rows},
            {("tasks", "BY DEFAULT"), ("events", "BY DEFAULT")},
        )

    def test_ensure_schema_is_idempotent_and_safe_under_concurrency(self):
        pool = db.pool()
        errors = []
        barrier = threading.Barrier(4)

        def run():
            try:
                barrier.wait(timeout=HANG_GUARD_SECS)
                self.assertEqual(db.ensure_schema(pool), (db.LATEST_SCHEMA, db.LATEST_SCHEMA))
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(4)]
        [t.start() for t in threads]
        [t.join(timeout=HANG_GUARD_SECS) for t in threads]
        self.assertEqual(errors, [])

    def test_pending_migrations_apply_in_order_and_are_recorded(self):
        k.list_tasks()
        base = db.LATEST_SCHEMA  # the migrations that ship with the code are already applied
        shipped = [db.BASE_SCHEMA, *sorted(v for v, _ in db.MIGRATIONS)]
        migrations = [
            (db.LATEST_SCHEMA + 2, "CREATE TABLE m2 (x INTEGER)"),
            (db.LATEST_SCHEMA + 1, "CREATE TABLE m1 (x INTEGER)"),
        ]
        with (
            mock.patch.object(db, "MIGRATIONS", migrations),
            mock.patch.object(db, "LATEST_SCHEMA", db.LATEST_SCHEMA + 2),
        ):
            before, after = db.migrate()
            self.assertEqual((before, after), (base, base + 2))
            self.assertEqual(db.migrate(), (base + 2, base + 2))
        versions = [r["version"] for r in self.rows("SELECT version FROM schema_version ORDER BY version")]
        self.assertEqual(versions, [*shipped, base + 1, base + 2])

    def test_failed_migration_rolls_back_and_keeps_the_version(self):
        k.list_tasks()
        base = db.LATEST_SCHEMA
        bad = [(db.LATEST_SCHEMA + 1, "CREATE TABLE half (x INTEGER); SELECT 1/0")]
        with mock.patch.object(db, "MIGRATIONS", bad), mock.patch.object(db, "LATEST_SCHEMA", db.LATEST_SCHEMA + 1):
            with self.assertRaises(Exception):
                db.migrate()
        self.assertEqual(self.rows("SELECT MAX(version) AS v FROM schema_version")[0]["v"], base)
        self.assertEqual(self.rows("SELECT to_regclass('half')::text AS t")[0]["t"], None)
        # the advisory lock must not outlive the failure (it would hang every later start)
        self.assertEqual(db.migrate(), (base, base))

    def test_refuses_a_database_it_did_not_create(self):
        schema, url = helpers.create_schema("foreign")
        try:
            import psycopg

            with psycopg.connect(url, autocommit=True) as c:
                c.execute("CREATE TABLE tasks (id INTEGER)")
            with mock.patch.dict(os.environ, {"KANBAN_DATABASE_URL": url}):
                with self.assertRaises(RuntimeError) as cm:
                    db.pool()
            self.assertIn("refusing", str(cm.exception))
            self.assertNotIn("password", str(cm.exception))
        finally:
            db.close_pool()
            helpers.drop_schema(schema)
            db.close_pool()


class TestSessions(TempDBTestCase):
    def test_error_rolls_back_every_statement_of_the_session(self):
        k.list_tasks()
        with self.assertRaises(ZeroDivisionError):
            with k._session(write=True) as c:
                c.execute("INSERT INTO boards(name) VALUES ('rolled-back')")
                raise ZeroDivisionError
        with k._session(write=False) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM boards WHERE name='rolled-back'", last=True).fetchone())

    def test_failing_statement_in_a_batch_aborts_the_whole_batch(self):
        k.list_tasks()
        with self.assertRaises(Exception):
            with k._session(write=True) as c:
                c.batch(("INSERT INTO boards(name) VALUES ('half')", None), ("SELECT 1/0", None))
        with k._session(write=False) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM boards WHERE name='half'", last=True).fetchone())

    def test_pool_survives_errors(self):
        for _ in range(db._pool_size()[1] * 3):  # more failures than connections: none may leak
            with self.assertRaises(ZeroDivisionError):
                with k._session(write=True):
                    raise ZeroDivisionError
        self.assertEqual(k.list_tasks(), [])

    def test_read_session_is_one_snapshot_and_read_only(self):
        k.list_tasks()
        with k._session(write=False) as c:
            with self.assertRaises(Exception):
                c.execute("INSERT INTO boards(name) VALUES ('nope')")


class TestRoundTrips(TempDBTestCase):
    """The performance budget on a remote database is round trips. Counted per operation with the
    lazy reap check throttled away (it is at most one extra trip, once a second)."""

    def setUp(self):
        super().setUp()
        k.list_tasks()
        patcher = mock.patch.object(k, "REAP_THROTTLE_SECS", 3600)
        patcher.start()
        self.addCleanup(patcher.stop)
        k.reap()

    def trips(self, fn, *a, **kw):
        with db.count_round_trips() as n:
            out = fn(*a, **kw)
        return n["round_trips"], out

    def test_budgets(self):
        t = k.add_task("one", repo="be-app")
        n, claimed = self.trips(k.claim, "W1", lane="worker")
        self.assertEqual(claimed["id"], t["id"])
        self.assertLessEqual(n, 6, "claim is budgeted at 6 round trips")
        self.assertLessEqual(n, 3)
        n, _ = self.trips(k.claim, "W1", t["id"])
        self.assertLessEqual(n, 3)
        n, _ = self.trips(k.update, t["id"], "W1", status="in_progress", note="x")
        self.assertLessEqual(n, 3)
        n, _ = self.trips(k.heartbeat, "W1", t["id"], "hb")
        self.assertEqual(n, 1)
        n, got = self.trips(k.get_task, t["id"])
        self.assertEqual(n, 1)
        n, _ = self.trips(k.list_tasks)
        self.assertLessEqual(n, 2)
        n, _ = self.trips(k.board_view, closed_limit=50, closed_days=7)
        self.assertLessEqual(n, 4)
        n, _ = self.trips(k.agents)
        self.assertEqual(n, 1)
        n, _ = self.trips(k.needs_me)
        self.assertLessEqual(n, 4)
        self.assertEqual(got["status"], "in_progress")

    def test_claim_with_nothing_to_claim_is_cheap(self):
        n, out = self.trips(k.claim, "W1", lane="worker")
        self.assertIsNone(out)
        self.assertLessEqual(n, 2)


class TestReapThrottle(TempDBTestCase):
    def setUp(self):
        super().setUp()
        k.list_tasks()
        patcher = mock.patch.object(k, "REAP_THROTTLE_SECS", 1.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        k._reap_state["at"] = None
        self.clock = self.fake_clock()

    def reaps_during(self, fn):
        with mock.patch.object(k, "_reap_at", wraps=k._reap_at) as spy:
            fn()
        return spy.call_count

    def test_at_most_one_lazy_reap_per_second(self):
        calls = lambda: [k.list_tasks() for _ in range(5)]  # noqa: E731
        self.assertEqual(self.reaps_during(calls), 1)
        self.clock.advance(0.5)
        self.assertEqual(self.reaps_during(calls), 0)
        self.clock.advance(0.6)
        self.assertEqual(self.reaps_during(calls), 1)

    def test_clock_going_backwards_does_not_disable_reaping(self):
        self.reaps_during(k.list_tasks)
        self.clock.advance(-3600)
        self.assertEqual(self.reaps_during(k.list_tasks), 1)

    def test_explicit_reap_is_never_throttled(self):
        self.assertEqual(self.reaps_during(lambda: [k.reap(), k.reap()]), 2)

    def test_lease_expiry_is_still_stamped_lazily(self):
        t = k.add_task("held")
        k.claim("W1", t["id"], lease_secs=60)
        self.clock.advance(120)
        got = k.get_task(t["id"])  # the lazy check runs before the read
        self.assertTrue(got["stale"])
        self.assertIsNotNone(got["reaped_at"])
        kinds = [e["kind"] for e in got["events"]]
        self.assertIn("lease_expired", kinds)

    def test_expired_pause_returns_to_todo_lazily(self):
        t = k.add_task("paused")
        k.claim("W1", t["id"])
        k.pause(t["id"], "W1", "+30m", note="429")
        self.clock.advance(31 * 60)
        got = k.get_task(t["id"])
        self.assertEqual(got["status"], "todo")
        self.assertEqual(got["assignee"], "")
        self.assertEqual(got["resume_hint"], "W1")


if __name__ == "__main__":
    unittest.main()

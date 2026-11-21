"""runtime: leader election, background job runner, readiness, log lines, as_system."""

import json
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from agent_kanban import auth as auth_pkg
from agent_kanban.server import runtime
from agent_kanban.storage import db
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase


class _Lines:
    """Captures runtime._write_line; `wait()` blocks until a line arrived (no sleeping)."""

    def __init__(self):
        self.lines = []
        self._arrived = threading.Event()

    def __call__(self, line):
        self.lines.append(line)
        self._arrived.set()

    def wait(self):
        assert self._arrived.wait(HANG_GUARD_SECS), "no log line was written"
        return self.lines


class TestLogLines(unittest.TestCase):
    def capture(self, **env):
        lines = _Lines()
        self.enterContext(mock.patch.object(runtime, "_write_line", lines))
        self.enterContext(mock.patch.dict("os.environ", env))
        return lines

    def test_access_line_has_no_query_string(self):
        lines = self.capture(LOG_FORMAT="")
        runtime.access("GET", "/api/board?token=hunter2&board=x", 200, 12.34, "abc123")
        (line,) = lines.lines
        self.assertIn("GET /api/board 200 12.3ms rid=abc123", line)
        self.assertNotIn("hunter2", line)
        self.assertNotIn("?", line)

    def test_access_line_json(self):
        lines = self.capture(LOG_FORMAT="json")
        runtime.access("POST", "/api/add?x=1", 413, 0.04, "r1")
        rec = json.loads(lines.lines[0])
        self.assertEqual(
            {k: rec[k] for k in ("msg", "method", "path", "status", "rid")},
            {"msg": "access", "method": "POST", "path": "/api/add", "status": 413, "rid": "r1"},
        )
        self.assertIn("ts", rec)
        self.assertIn("ms", rec)

    def test_control_characters_cannot_forge_a_second_log_line(self):
        lines = self.capture(LOG_FORMAT="")
        runtime.access("GET", "/a\r\n2026 access GET /admin 200", 200, 1, "r")
        self.assertEqual(len(lines.lines), 1)
        self.assertNotIn("\n", lines.lines[0])
        self.assertNotIn("\r", lines.lines[0])

    def test_request_ids_from_clients_must_be_plain(self):
        self.assertEqual(runtime.new_request_id("trace-1.a_B"), "trace-1.a_B")
        for bad in ("", None, "a b", "x" * 65, "a\nb", "é"):
            rid = runtime.new_request_id(bad)
            self.assertRegex(rid, r"^[0-9a-f]{16}$")


class TestAsSystem(unittest.TestCase):
    def test_enters_authz_system_principal_when_authz_exists(self):
        trace = []

        class Use:
            def __init__(self, p):
                self.p = p

            def __enter__(self):
                trace.append(("enter", self.p))

            def __exit__(self, *a):
                trace.append(("exit", self.p))

        fake = SimpleNamespace(system=lambda: "SYSTEM", use=Use)
        with mock.patch.object(auth_pkg, "authz", fake, create=True):
            with runtime.as_system():
                trace.append(("body", None))
        self.assertEqual(trace, [("enter", "SYSTEM"), ("body", None), ("exit", "SYSTEM")])


class TestLeader(TempDBTestCase):
    def setUp(self):
        super().setUp()
        db.pool()  # schema exists
        self.enterContext(mock.patch.object(runtime, "_write_line"))
        self.leaders = []

    def tearDown(self):
        for leader in self.leaders:
            leader.close()
        super().tearDown()

    def leader(self, **kw):
        kw.setdefault("retry_secs", 0)
        kw.setdefault("verify_secs", 0)  # re-verify against pg_locks on every check
        leader = runtime.Leader(**kw)
        self.leaders.append(leader)
        return leader

    def test_only_one_of_two_competing_leaders_holds_the_lock(self):
        a, b = self.leader(), self.leader()
        self.assertTrue(a.check())
        self.assertFalse(b.check())
        self.assertTrue(a.check(), "the holder re-verifies and stays leader")
        self.assertTrue(a.is_leader())
        self.assertFalse(b.is_leader())

    def test_leadership_moves_when_the_holder_closes(self):
        a, b = self.leader(), self.leader()
        self.assertTrue(a.check())
        self.assertFalse(b.check())
        a.close()
        self.assertFalse(a.is_leader())
        self.assertTrue(b.check())

    def test_leadership_moves_when_the_holders_connection_drops(self):
        a, b = self.leader(), self.leader()
        self.assertTrue(a.check())
        pid = a._conn.info.backend_pid
        with db.pool().connection() as c:
            c.execute("SELECT pg_terminate_backend(%s)", (pid,))
        self.assertFalse(a.check(), "a dead connection means the lock is gone: not leader any more")
        self.assertFalse(a.is_leader())
        self.assertTrue(b.check())

    def test_followers_do_not_hammer_the_database(self):
        a, b = self.leader(), self.leader(retry_secs=3600)
        self.assertTrue(a.check())
        self.assertFalse(b.check())  # first attempt
        a.close()
        self.assertFalse(b.check(), "retries only after retry_secs, even though the lock is free now")

    def test_locks_of_different_keys_or_schemas_do_not_collide(self):
        a, other_key = self.leader(), self.leader(key=runtime.LEADER_KEY + 1)
        self.assertTrue(a.check())
        self.assertTrue(other_key.check())

    def test_is_leader_module_function_follows_the_active_runner(self):
        self.assertFalse(runtime.is_leader())
        leader = self.leader()
        ran = threading.Event()
        runner = runtime.JobRunner(leader, [runtime.Job("t", ran.set, 3600)])
        runner.start()
        try:
            self.assertTrue(ran.wait(HANG_GUARD_SECS))
            self.assertTrue(runtime.is_leader())
        finally:
            runner.stop()
        self.assertFalse(runtime.is_leader())


class TestJobRunner(TempDBTestCase):
    def setUp(self):
        super().setUp()
        db.pool()
        self.enterContext(mock.patch.object(runtime, "_write_line"))

    def runner(self, counter, **leader_kw):
        leader = runtime.Leader(retry_secs=0.02, verify_secs=0)
        return runtime.JobRunner(leader, [runtime.Job("count", counter, 0.02)])

    def test_only_the_leader_process_runs_the_loops_and_a_follower_takes_over(self):
        ran_a, ran_b = threading.Semaphore(0), threading.Semaphore(0)
        runs = {"a": 0, "b": 0}

        def job(name, sem):
            def fn():
                runs[name] += 1
                sem.release()

            return fn

        a, b = self.runner(job("a", ran_a)), self.runner(job("b", ran_b))
        a.start()
        self.assertTrue(ran_a.acquire(timeout=HANG_GUARD_SECS))
        b.start()
        try:
            for _ in range(3):  # a keeps running, b never does while a holds the lock
                self.assertTrue(ran_a.acquire(timeout=HANG_GUARD_SECS))
            self.assertEqual(runs["b"], 0)
            a.stop()  # releases the lock: b takes over
            self.assertTrue(ran_b.acquire(timeout=HANG_GUARD_SECS))
            self.assertGreaterEqual(runs["b"], 1)
        finally:
            a.stop()
            b.stop()

    def test_a_failing_job_is_logged_and_retried_not_fatal(self):
        calls = threading.Semaphore(0)
        n = {"n": 0}

        def flaky():
            n["n"] += 1
            calls.release()
            if n["n"] == 1:
                raise RuntimeError("boom")

        r = self.runner(flaky)
        r.start()
        try:
            self.assertTrue(calls.acquire(timeout=HANG_GUARD_SECS))
            self.assertTrue(calls.acquire(timeout=HANG_GUARD_SECS), "the loop survived the exception")
        finally:
            r.stop()

    def test_disabled_job_never_runs_and_takes_no_leadership(self):
        ran = []
        leader = runtime.Leader(retry_secs=0.02, verify_secs=0)
        job = runtime.Job("off", lambda: ran.append(1), 0.02, enabled=lambda: False)
        r = runtime.JobRunner(leader, [job, runtime.Job("on", threading.Event().set, 3600)])
        r.start()
        try:
            self.assertFalse(ran)
        finally:
            r.stop()
        self.assertFalse(ran)

    def test_jobs_run_as_system(self):
        entered = threading.Event()
        order = []

        class Use:
            def __init__(self, p):
                pass

            def __enter__(self):
                order.append("enter")

            def __exit__(self, *a):
                order.append("exit")

        fake = SimpleNamespace(system=lambda: "S", use=Use)

        def job():
            order.append("job")
            entered.set()

        with mock.patch.object(auth_pkg, "authz", fake, create=True):
            r = self.runner(job)
            r.start()
            try:
                self.assertTrue(entered.wait(HANG_GUARD_SECS))
            finally:
                r.stop()
        self.assertEqual(order[:2], ["enter", "job"])


class TestReadiness(TempDBTestCase):
    def test_ready_when_the_database_answers(self):
        self.assertEqual(runtime.ready(), (True, ""))

    def test_not_ready_without_leaking_connection_details(self):
        secret = "pw" + "-hunter2"
        with mock.patch.object(db, "pool", side_effect=RuntimeError(f"cannot connect user=bob password={secret}")):
            ok, reason = runtime.ready()
        self.assertFalse(ok)
        self.assertEqual(reason, "database unavailable")

    def test_slow_database_times_out_and_probes_do_not_pile_up(self):
        release = threading.Event()
        started = []

        def slow_pool():
            started.append(1)
            release.wait(HANG_GUARD_SECS)
            raise RuntimeError("gone")

        with mock.patch.object(db, "pool", slow_pool):
            self.assertEqual(runtime.ready(timeout=0.05), (False, "database timeout"))
            self.assertEqual(runtime.ready(timeout=0.05), (False, "database timeout"))
            self.assertEqual(len(started), 1, "a probe is still in flight: no second one is started")
            release.set()
            t = runtime._ready_state["thread"]
            t.join(HANG_GUARD_SECS)
        self.assertEqual(runtime.ready(), (True, ""))


if __name__ == "__main__":
    unittest.main()

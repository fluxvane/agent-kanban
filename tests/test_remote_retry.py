"""The remote client on a 5xx (#8043): reads (GET and read-only RPC) and op_id-carrying writes are
retried with a short backoff; a write without an op_id is never retried blindly, and the failure says
so (with the op_id when there is one)."""

import unittest
from unittest import mock

from agent_kanban.client import remote
from tests.helpers import TempDBTestCase

DOWN = (502, b'{"error":"bad gateway"}')
OK = (200, b'{"ok": true}')


class Flaky:
    """A stand-in for RemoteCore._send: answers from a script, recording every call."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, method, path, payload, **kw):
        self.calls.append((method, path))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class TestRetry(TempDBTestCase):
    def rc(self, transport):
        rc = remote.RemoteCore("http://127.0.0.1:9")
        rc._send = transport
        self.addCleanup(rc.close)
        return rc

    def test_get_retries_a_502_twice_then_succeeds(self):
        t = Flaky(DOWN, DOWN, OK)
        with mock.patch("time.sleep"):
            out = self.rc(t).whoami()
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(t.calls), 3)

    def test_get_gives_up_after_two_retries_without_an_op_note(self):
        t = Flaky(DOWN, DOWN, DOWN)
        with mock.patch("time.sleep"), self.assertRaisesRegex(remote.RemoteError, "answered HTTP 502: bad gateway$"):
            self.rc(t).whoami()
        self.assertEqual(len(t.calls), 3)

    def test_read_rpc_retries(self):
        t = Flaky(DOWN, OK)
        with mock.patch("time.sleep"):
            out = self.rc(t).list_tasks()
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(t.calls), 2)

    def test_write_with_an_op_id_retries(self):
        t = Flaky(DOWN, OK)
        with mock.patch("time.sleep"):
            out = self.rc(t).claim("W1", 5, op_id="op-1")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(t.calls), 2)

    def test_write_with_a_positional_op_id_retries_and_reports_it(self):
        t = Flaky(DOWN, DOWN, DOWN)
        with mock.patch("time.sleep") as sleep, self.assertRaises(remote.RemoteError) as cm:
            self.rc(t).claim("W1", 5, None, None, "op-9")
        self.assertIn("op_id=op-9", str(cm.exception))
        self.assertIn("at most once", str(cm.exception))
        self.assertEqual(len(t.calls), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_write_without_an_op_id_is_never_retried_and_says_so(self):
        t = Flaky(DOWN, OK)
        with mock.patch("time.sleep"), self.assertRaises(remote.RemoteError) as cm:
            self.rc(t).claim("W1", 5)
        self.assertIn("no op_id was sent", str(cm.exception))
        self.assertIn("may have landed", str(cm.exception))
        self.assertEqual(len(t.calls), 1)  # the scripted OK was never consumed

    def test_connection_failure_on_a_write_reports_the_op_id(self):
        t = Flaky(remote.RemoteConnectionError("cannot reach http://127.0.0.1:9: refused"))
        with self.assertRaises(remote.RemoteConnectionError) as cm:
            self.rc(t).claim("W1", 5, op_id="op-7")
        self.assertIn("op_id=op-7", str(cm.exception))

    def test_connection_failure_on_a_read_is_plain(self):
        t = Flaky(remote.RemoteConnectionError("cannot reach http://127.0.0.1:9: refused"))
        with self.assertRaises(remote.RemoteConnectionError) as cm:
            self.rc(t).list_tasks()
        self.assertNotIn("op_id", str(cm.exception))


class TestOpIdOf(unittest.TestCase):
    def test_kwarg_and_positional(self):
        self.assertEqual(remote._op_id_of({"fn": "claim", "args": [], "kwargs": {"op_id": "k"}}), "k")
        self.assertEqual(remote._op_id_of({"fn": "claim", "args": ["W1", 5, None, None, "p"], "kwargs": {}}), "p")
        self.assertEqual(remote._op_id_of({"fn": "update", "args": list(range(10)) + ["u"], "kwargs": {}}), "u")

    def test_nothing_there(self):
        self.assertIsNone(remote._op_id_of({"fn": "claim", "args": ["W1"], "kwargs": {}}))
        self.assertIsNone(remote._op_id_of({"fn": "list_tasks", "args": [], "kwargs": {}}))
        self.assertIsNone(remote._op_id_of(None))
        self.assertIsNone(remote._op_id_of("not a dict"))


if __name__ == "__main__":
    unittest.main()

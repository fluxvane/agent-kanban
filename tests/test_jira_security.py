"""security sweep of the Jira surfaces: no token / ciphertext in answers, events or tracebacks, the
authz matrix of every core Jira entry point, and input validation. Findings: history/20261020-jira-sync/security.md.
"""

import json
import os
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import jira as jira_core
from agent_kanban.integrations import jira
from agent_kanban.integrations import jira_accounts as ja
from tests.authz_helpers import ACTORS, HIDDEN, NO_PRINCIPAL
from tests.jira_fakes import FakeJiraError, JiraFixture, fake_token
from tests.test_jira_accounts import HAVE_CRYPTO, JiraAccountsCase

STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"
PKG_DIR = os.sep + "agent_kanban" + os.sep


def _secret_markers():
    """What must never sit in a traceback frame: refresh tokens (`rt_`), the client secret, sealed blobs."""
    return ("rt_", "cs_" + "s" * 16, "v1:")


class _CleanTraceback:
    def assert_no_secret_in_traceback(self, err):
        """Sentry records every frame's locals: none of the package's frames on `err` may hold a secret, and
        nothing is chained (a chained exception brings its own frames)."""
        self.assertIsNone(err.__cause__)
        self.assertIsNone(err.__context__)
        for frame, _ in traceback.walk_tb(err.__traceback__):
            if PKG_DIR not in frame.f_code.co_filename:
                continue
            for name, value in frame.f_locals.items():
                text = repr(value)
                for marker in _secret_markers():
                    self.assertNotIn(marker, text, f"{frame.f_code.co_name}: local {name!r} holds a secret")


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class TestRefreshFailureCarriesNoSecret(JiraAccountsCase, _CleanTraceback):
    def _raise(self):
        try:
            ja.access_token(self.uid, http=self.fake)
        except jira.JiraError as e:
            return e
        self.fail("access_token did not raise")

    def test_transient_refresh_failure(self):
        self.connect()
        self.expire()
        self.fake.fail_status = 503
        err = self._raise()
        self.assertEqual(err.code, "http_503")
        self.assert_no_secret_in_traceback(err)

    def test_rate_limited_keeps_retry_after(self):
        self.connect()
        self.expire()
        self.fake.fail_status = 429
        err = self._raise()
        self.assertEqual(err.code, "rate_limited")
        self.assertIsNotNone(err.retry_after)
        self.assert_no_secret_in_traceback(err)

    def test_failure_after_the_refresh_is_internal(self):
        self.connect()
        self.expire()
        with mock.patch.object(ja.secretbox, "seal", side_effect=RuntimeError("boom")):
            err = self._raise()
        self.assertEqual(err.code, "internal")
        self.assert_no_secret_in_traceback(err)


class TestCoreJiraErrors(JiraFixture, _CleanTraceback):
    def test_refresh_failure_is_a_fixed_400_not_a_500(self):
        with mock.patch.object(jira_core, "_token", side_effect=FakeJiraError("rate_limited")):
            outcome, msg = self.run_as("admin", k.jira_projects)
            self.assertEqual(outcome, "error")
            self.assertIn("rate_limited", msg)
            with authz.use(self.principals["admin"]):
                try:
                    k.jira_board_set("alpha", "PROJ", {"done": "31"})
                except jira_core.JiraProblem as e:
                    err = e
                else:
                    self.fail("no JiraProblem")
        self.assertEqual(err.code, "rate_limited")
        self.assertIsNone(err.__context__)
        self.assertEqual(self.jira.calls, [])

    def test_client_error_chains_nothing(self):
        self.jira.fail["projects"] = FakeJiraError("http_503")
        with authz.use(self.principals["admin"]):
            try:
                k.jira_projects()
            except jira_core.JiraProblem as e:
                err = e
            else:
                self.fail("no JiraProblem")
        self.assertEqual(err.code, "http_503")
        self.assertIsNone(err.__context__)

    def test_anonymous_projects_is_auth_required(self):
        self.assertEqual(self.run_as("anonymous", k.jira_projects)[0], "auth")
        self.assertEqual(self.token_calls, [])


class TestNoTokenInAnswersOrEvents(JiraFixture):
    def test_sentinel_token_never_leaves_the_server(self):
        admin = self.users["admin"]["id"]
        token = fake_token(admin)
        outs = []
        for fn in (
            lambda: k.jira_board_set("alpha", "PROJ", {"done": "31"}),
            k.jira_projects,
            lambda: k.jira_statuses("alpha"),
            lambda: k.jira_board("alpha"),
            lambda: k.jira_import("alpha", "PROJ-1"),
        ):
            outcome, out = self.run_as("admin", fn)
            self.assertEqual(outcome, "ok", out)
            outs.append(out)
        tid = outs[-1]["id"]
        self.sql(
            "UPDATE jira_sync SET pending='done', state='failed', last_error_code='http_400' WHERE task_id=%s", (tid,)
        )
        for fn in (lambda: k.jira_retry(tid), lambda: k.needs_me("alpha"), lambda: k.get_task(tid)):
            outcome, out = self.run_as("admin", fn)
            self.assertEqual(outcome, "ok", out)
            outs.append(out)
        self.assertTrue(any(c[1] == token for c in self.jira.calls), "the fake token was used")
        self.assertNotIn(token, k.dumps(outs))
        dump = json.dumps(
            [
                self.sql("SELECT * FROM events"),
                self.sql("SELECT * FROM board_jira"),
                self.sql("SELECT * FROM jira_sync"),
                self.sql("SELECT * FROM tasks"),
            ],
            default=str,
        )
        self.assertNotIn(token, dump)


class TestAuthzMatrix(JiraFixture):
    """Login is the gate (auth/authz.py): every signed-in user or token may act; anonymous / revoked -> 401;
    a disabled user sees a hidden board (404), and has no usable Jira token."""

    def setUp(self):
        super().setUp()
        self.connected.discard(self.users["ghost"]["id"])  # access_token() answers None for a disabled user
        self.map_board()
        self.tid = self.fresh_task()
        self.sql(
            "INSERT INTO jira_sync(task_id, issue_key, pending, state, updated_at) VALUES(%s,'PROJ-9','done','failed',%s)",
            (self.tid, time.time()),
        )

    def expected(self, actor, board_scoped=True):
        if actor in NO_PRINCIPAL:
            return "auth"
        if actor in HIDDEN or actor == "outsider":
            # a disabled user and a non-member get the same hidden 'not found' on board-scoped calls
            return "hidden" if board_scoped else "error" if actor in HIDDEN else "ok"
        return "ok"

    def test_matrix(self):
        cases = {
            "jira_board": (lambda: k.jira_board("alpha"), True),
            "jira_statuses": (lambda: k.jira_statuses("alpha", "PROJ"), True),
            "jira_board_set": (lambda: k.jira_board_set("alpha", "PROJ", {"done": "31"}), True),
            "jira_import": (lambda: k.jira_import("alpha", "PROJ-1"), True),
            "jira_retry": (lambda: k.jira_retry(self.tid), True),
            "jira_projects": (k.jira_projects, False),
            "jira_board_remove": (lambda: k.jira_board_remove("alpha"), True),
        }
        for name, (fn, scoped) in cases.items():
            for actor in ACTORS:
                if name != "jira_board_remove":
                    self.map_board()
                outcome, detail = self.run_as(actor, fn)
                self.assertEqual(outcome, self.expected(actor, scoped), f"{name} as {actor}: {detail}")

    def test_hidden_task_retry_is_not_found(self):
        self.assertEqual(self.run_as("admin", lambda: k.jira_retry(10**12))[0], "hidden")


class TestValidation(JiraFixture):
    def setUp(self):
        super().setUp()
        self.map_board()

    def test_bad_keys_and_statuses_are_rejected_before_any_jira_call(self):
        bad = [
            lambda: k.jira_import("alpha", "proj 1"),
            lambda: k.jira_import("alpha", "PROJ-1/../../x"),
            lambda: k.jira_import("alpha", "PROJ-" + "1" * 10),
            lambda: k.jira_import("alpha", 123),
            lambda: k.jira_import("alpha", "PROJ-1", mode="evil"),
            lambda: k.jira_import("alpha", "PROJ-1", lane="no such/lane"),
            lambda: k.jira_import("alpha", "OTHER-1"),
            lambda: k.jira_statuses("alpha", "proj"),
            lambda: k.jira_statuses("alpha", "A" * 11),
            lambda: k.jira_board_set("alpha", "PROJ", {"todo": "1", "done": "31"}),
            lambda: k.jira_board_set("alpha", "PROJ", {"cancelled": "41"}),
            lambda: k.jira_board_set("alpha", "PROJ", {"done": "31/../x"}),
            lambda: k.jira_board_set("alpha", "PROJ", {"done": True}),
            lambda: k.jira_board_set("alpha", "PROJ", "done=31"),
            lambda: k.jira_board_set("alpha", "PROJ", {"done": "31"}, comment_on_done="yes"),
        ]
        for i, fn in enumerate(bad):
            outcome, detail = self.run_as("admin", fn)
            self.assertEqual(outcome, "error", f"case {i}: {detail}")
        self.assertEqual(self.jira.calls, [])

    def test_unknown_status_id_is_rejected(self):
        outcome, detail = self.run_as("admin", lambda: k.jira_board_set("alpha", "PROJ", {"done": "999"}))
        self.assertEqual(outcome, "error")
        self.assertIn("unknown_status", detail)

    def test_client_validates_before_sending(self):
        def no_http(*_a):
            raise AssertionError("no request expected")

        cloud = "11111111-2222-3333-4444-555555555555"
        at = "at_" + "x" * 32
        for call in (
            lambda: jira.issue(at, cloud, "PROJ-1/../../admin", http=no_http),
            lambda: jira.issue(at, "../../evil", "PROJ-1", http=no_http),
            lambda: jira.statuses(at, cloud, "proj", http=no_http),
            lambda: jira.transition(at, cloud, "PROJ-1", "1;2", http=no_http),
            lambda: jira.projects("at_\r\nX-Evil: 1", cloud, http=no_http),
        ):
            with self.assertRaises(ValueError):
                call()


class TestClientParsing(unittest.TestCase):
    def nested(self, status=200):
        body = b"[" * 100_000 + b"]" * 100_000  # under 1 MiB, deeper than the JSON parser recurses

        def http(*_a):
            return status, {}, body

        return http

    def test_deeply_nested_answer_is_not_json(self):
        with self.assertRaises(jira.JiraError) as cm:
            jira.accessible_resources("at_" + "x" * 32, http=self.nested())
        self.assertEqual(cm.exception.code, "not_json")

    def test_deeply_nested_oauth_error_is_a_plain_http_error(self):
        with self.assertRaises(jira.JiraError) as cm:
            jira.refresh("rt_" + "y" * 32, http=self.nested(400))
        self.assertEqual(cm.exception.code, "http_400")

    def test_only_atlassian_hosts(self):
        for url in (jira.AUTHORIZE_URL, jira.TOKEN_URL, jira.REVOKE_URL, jira.RESOURCES_URL, jira.API_BASE):
            self.assertRegex(url, r"^https://(auth|api)\.atlassian\.com/")
        self.assertTrue(any(isinstance(hd, jira._NoRedirect) for hd in jira._opener.handlers))
        self.assertIsNone(jira._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example"))


class TestJiraJs(unittest.TestCase):
    def setUp(self):
        self.src = (STATIC / "jira.js").read_text(encoding="utf-8")

    def test_connect_navigates_only_to_atlassian(self):
        self.assertIn('"https://auth.atlassian.com/authorize?"', self.src)
        self.assertIn("redirect.startsWith(ATLASSIAN_AUTHORIZE)", self.src)
        self.assertNotIn("/^https?:\\/\\//i.test(redirect)", self.src)

    def test_no_html_sinks(self):
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            self.assertNotIn(sink, self.src)


if __name__ == "__main__":
    unittest.main()

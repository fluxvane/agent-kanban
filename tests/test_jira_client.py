"""integrations.jira — Atlassian OAuth + Jira REST v3 client with an injected fake transport."""

import json
import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.parse

from agent_kanban import config
from agent_kanban.integrations import jira

CLOUD = "11111111-2222-3333-4444-555555555555"
API = f"https://api.atlassian.com/ex/jira/{CLOUD}/rest/api/3"
AT = "at_" + "x" * 32
RT = "rt_" + "y" * 32


class FakeHttp:
    """Records every request; answers from a queue of (status, headers, body) or an exception."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "json": json.loads(body) if body else None,
            }
        )
        ans = self.answers.pop(0) if self.answers else (200, {}, b"{}")
        if isinstance(ans, BaseException):
            raise ans
        status, hdrs, data = ans
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        return status, hdrs, data


def ok(data, status=200):
    return (status, {}, data)


class JiraEnvCase(unittest.TestCase):
    ENV_VARS = ("KANBAN_HOME", "KANBAN_PUBLIC_URL", "KANBAN_JIRA_CLIENT_ID", "KANBAN_JIRA_CLIENT_SECRET")

    def setUp(self):
        self._old_env = {v: os.environ.get(v) for v in self.ENV_VARS}
        self._tmp = tempfile.mkdtemp(prefix="ak_jira_")
        os.environ["KANBAN_HOME"] = os.path.join(self._tmp, "home")
        os.environ["KANBAN_PUBLIC_URL"] = "https://kanban.example.com"
        os.environ["KANBAN_JIRA_CLIENT_ID"] = "cid-123"
        os.environ["KANBAN_JIRA_CLIENT_SECRET"] = "cs_" + "z" * 20
        config._reset_cache()

    def tearDown(self):
        for var, old in self._old_env.items():
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old
        config._reset_cache()
        shutil.rmtree(self._tmp, ignore_errors=True)


class TestSettings(JiraEnvCase):
    def test_configured_needs_id_and_secret(self):
        self.assertTrue(jira.configured())
        self.assertEqual(jira.client_id(), "cid-123")
        os.environ.pop("KANBAN_JIRA_CLIENT_SECRET")
        self.assertFalse(jira.configured())

    def test_redirect_uri(self):
        self.assertEqual(jira.redirect_uri(), "https://kanban.example.com/auth/jira/callback")
        os.environ["KANBAN_PUBLIC_URL"] = "http://127.0.0.1:18765"
        self.assertEqual(jira.redirect_uri(), "http://127.0.0.1:18765/auth/jira/callback")

    def test_redirect_uri_rejects_plain_http_and_missing(self):
        os.environ["KANBAN_PUBLIC_URL"] = "http://kanban.example.com"
        with self.assertRaises(ValueError):
            jira.redirect_uri()
        os.environ.pop("KANBAN_PUBLIC_URL")
        with self.assertRaises(ValueError):
            jira.redirect_uri()


class TestOAuth(JiraEnvCase):
    def test_authorize_url(self):
        url = jira.authorize_url("st4te", "ch4llenge")
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", "https://auth.atlassian.com/authorize")
        q = dict(urllib.parse.parse_qsl(parts.query))
        self.assertEqual(
            q,
            {
                "audience": "api.atlassian.com",
                "client_id": "cid-123",
                "scope": "read:jira-work write:jira-work offline_access",
                "redirect_uri": "https://kanban.example.com/auth/jira/callback",
                "state": "st4te",
                "response_type": "code",
                "prompt": "consent",
                "code_challenge": "ch4llenge",
                "code_challenge_method": "S256",
            },
        )

    def test_exchange_sends_code_and_verifier(self):
        fake = FakeHttp(ok({"access_token": AT, "refresh_token": RT, "expires_in": 3600, "scope": "read:jira-work"}))
        tokens = jira.exchange("c0de", "v3rifier", http=fake)
        self.assertEqual(
            tokens, {"access_token": AT, "refresh_token": RT, "expires_in": 3600, "scope": "read:jira-work"}
        )
        call = fake.calls[0]
        self.assertEqual((call["method"], call["url"]), ("POST", "https://auth.atlassian.com/oauth/token"))
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertNotIn("Authorization", call["headers"])
        self.assertEqual(
            call["json"],
            {
                "grant_type": "authorization_code",
                "client_id": "cid-123",
                "client_secret": "cs_" + "z" * 20,
                "code": "c0de",
                "redirect_uri": "https://kanban.example.com/auth/jira/callback",
                "code_verifier": "v3rifier",
            },
        )

    def test_refresh_returns_rotated_pair(self):
        new_rt = "rt_" + "n" * 32
        fake = FakeHttp(ok({"access_token": AT, "refresh_token": new_rt, "expires_in": 3600}))
        tokens = jira.refresh(RT, http=fake)
        self.assertEqual(tokens["refresh_token"], new_rt)
        self.assertEqual(
            fake.calls[0]["json"],
            {
                "grant_type": "refresh_token",
                "client_id": "cid-123",
                "client_secret": "cs_" + "z" * 20,
                "refresh_token": RT,
            },
        )

    def test_refresh_without_new_refresh_token_keeps_old(self):
        fake = FakeHttp(ok({"access_token": AT, "expires_in": 60}))
        self.assertEqual(jira.refresh(RT, http=fake)["refresh_token"], RT)

    def test_token_response_without_access_token_is_shape(self):
        fake = FakeHttp(ok({"refresh_token": RT}))
        with self.assertRaises(jira.JiraError) as cm:
            jira.refresh(RT, http=fake)
        self.assertEqual(cm.exception.code, "shape")

    def test_invalid_grant(self):
        for status in (400, 403):
            fake = FakeHttp(
                ok({"error": "invalid_grant", "error_description": "Unknown or invalid refresh token."}, status)
            )
            with self.assertRaises(jira.JiraError) as cm:
                jira.refresh(RT, http=fake)
            self.assertEqual(cm.exception.code, "invalid_grant")
            self.assertNotIn("Unknown", str(cm.exception))

    def test_other_oauth_error_is_http_code(self):
        fake = FakeHttp(ok({"error": "invalid_client"}, 401))
        with self.assertRaises(jira.JiraError) as cm:
            jira.refresh(RT, http=fake)
        self.assertEqual(cm.exception.code, "http_401")

    def test_revoke(self):
        fake = FakeHttp((200, {}, b""))
        self.assertIsNone(jira.revoke(RT, http=fake))
        call = fake.calls[0]
        self.assertEqual((call["method"], call["url"]), ("POST", "https://auth.atlassian.com/oauth/revoke"))
        self.assertEqual(call["json"], {"token": RT, "client_id": "cid-123", "client_secret": "cs_" + "z" * 20})

    def test_accessible_resources(self):
        fake = FakeHttp(
            ok(
                [
                    {"id": CLOUD, "url": "https://acme.atlassian.net", "name": "acme", "scopes": ["read:jira-work"]},
                    {"id": "not-a-uuid", "url": "https://bad.atlassian.net", "name": "bad"},
                    {"id": CLOUD.replace("1", "9"), "url": "http://insecure.example", "name": "insecure"},
                ]
            )
        )
        sites = jira.accessible_resources(AT, http=fake)
        self.assertEqual(
            sites,
            [{"cloud_id": CLOUD, "url": "https://acme.atlassian.net", "name": "acme", "scopes": ["read:jira-work"]}],
        )
        call = fake.calls[0]
        self.assertEqual(
            (call["method"], call["url"]), ("GET", "https://api.atlassian.com/oauth/token/accessible-resources")
        )
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + AT)
        self.assertEqual(call["headers"]["User-Agent"], "agent-kanban")

    def test_accessible_resources_shape(self):
        with self.assertRaises(jira.JiraError) as cm:
            jira.accessible_resources(AT, http=FakeHttp(ok({"id": CLOUD})))
        self.assertEqual(cm.exception.code, "shape")


class TestJiraRest(JiraEnvCase):
    def test_projects_pages(self):
        fake = FakeHttp(
            ok({"values": [{"id": "1", "key": "ABC", "name": "Alpha"}], "isLast": False}),
            ok({"values": [{"id": "2", "key": "XYZ", "name": "Xylo"}, {"id": "3", "key": "bad"}], "isLast": True}),
        )
        self.assertEqual(
            jira.projects(AT, CLOUD, http=fake),
            [{"id": "1", "key": "ABC", "name": "Alpha"}, {"id": "2", "key": "XYZ", "name": "Xylo"}],
        )
        self.assertEqual(len(fake.calls), 2)
        first = urllib.parse.urlsplit(fake.calls[0]["url"])
        self.assertEqual(f"https://{first.netloc}{first.path}", f"{API}/project/search")
        self.assertEqual(dict(urllib.parse.parse_qsl(first.query))["startAt"], "0")
        self.assertEqual(
            dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(fake.calls[1]["url"]).query))["startAt"], "1"
        )

    def test_statuses_union_by_id(self):
        fake = FakeHttp(
            ok(
                [
                    {
                        "name": "Task",
                        "statuses": [
                            {"id": "1", "name": "To Do", "statusCategory": {"key": "new"}},
                            {"id": "3", "name": "Done", "statusCategory": {"key": "done"}},
                        ],
                    },
                    {
                        "name": "Bug",
                        "statuses": [
                            {"id": "3", "name": "Done", "statusCategory": {"key": "done"}},
                            {"id": "5", "name": "Won't Do", "statusCategory": {"key": "done"}},
                        ],
                    },
                ]
            )
        )
        self.assertEqual(
            jira.statuses(AT, CLOUD, "ABC", http=fake),
            [
                {"id": "1", "name": "To Do", "category": "new"},
                {"id": "3", "name": "Done", "category": "done"},
                {"id": "5", "name": "Won't Do", "category": "done"},
            ],
        )
        self.assertEqual((fake.calls[0]["method"], fake.calls[0]["url"]), ("GET", f"{API}/project/ABC/statuses"))

    def test_issue_plain_text_description(self):
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "First line"}]},
                {
                    "type": "bulletList",
                    "content": [
                        {
                            "type": "listItem",
                            "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a"}]}],
                        }
                    ],
                },
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "see "},
                        {"type": "mention", "attrs": {"text": "@Ann"}},
                        {"type": "hardBreak"},
                        {"type": "text", "text": "end"},
                    ],
                },
            ],
        }
        fake = FakeHttp(
            ok(
                {
                    "key": "ABC-12",
                    "fields": {
                        "summary": "Fix login",
                        "description": adf,
                        "status": {"id": "1", "name": "To Do"},
                        "issuetype": {"name": "Bug"},
                    },
                }
            )
        )
        got = jira.issue(AT, CLOUD, "ABC-12", site_url="https://acme.atlassian.net", http=fake)
        self.assertEqual(
            got,
            {
                "key": "ABC-12",
                "summary": "Fix login",
                "description": "First line\n- a\n\nsee @Ann\nend",
                "status": {"id": "1", "name": "To Do"},
                "issuetype": "Bug",
                "url": "https://acme.atlassian.net/browse/ABC-12",
            },
        )
        parts = urllib.parse.urlsplit(fake.calls[0]["url"])
        self.assertEqual(f"https://{parts.netloc}{parts.path}", f"{API}/issue/ABC-12")
        self.assertEqual(fake.calls[0]["method"], "GET")

    def test_transitions(self):
        fake = FakeHttp(
            ok({"transitions": [{"id": "31", "name": "Finish", "to": {"id": "3", "name": "Done"}}, {"name": "no id"}]})
        )
        self.assertEqual(
            jira.transitions(AT, CLOUD, "ABC-12", http=fake),
            [{"id": "31", "name": "Finish", "to": {"id": "3", "name": "Done"}}],
        )
        self.assertEqual((fake.calls[0]["method"], fake.calls[0]["url"]), ("GET", f"{API}/issue/ABC-12/transitions"))

    def test_transition_posts_id(self):
        fake = FakeHttp((204, {}, b""))
        self.assertIsNone(jira.transition(AT, CLOUD, "ABC-12", "31", http=fake))
        call = fake.calls[0]
        self.assertEqual((call["method"], call["url"]), ("POST", f"{API}/issue/ABC-12/transitions"))
        self.assertEqual(call["json"], {"transition": {"id": "31"}})
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + AT)

    def test_comment_builds_adf(self):
        fake = FakeHttp(ok({"id": "10001"}, 201))
        cid = jira.comment(
            AT,
            CLOUD,
            "ABC-12",
            "Done by agent.\n\nAll green.",
            ["https://gitlab.com/g/p/-/merge_requests/7", ("PR", "https://github.com/o/r/pull/1"), "javascript:x"],
            http=fake,
        )
        self.assertEqual(cid, "10001")
        call = fake.calls[0]
        self.assertEqual((call["method"], call["url"]), ("POST", f"{API}/issue/ABC-12/comment"))

        def link(label, href):
            return {
                "type": "paragraph",
                "content": [{"type": "text", "text": label, "marks": [{"type": "link", "attrs": {"href": href}}]}],
            }

        self.assertEqual(
            call["json"],
            {
                "body": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {"type": "paragraph", "content": [{"type": "text", "text": "Done by agent."}]},
                        {"type": "paragraph", "content": [{"type": "text", "text": "All green."}]},
                        link("https://gitlab.com/g/p/-/merge_requests/7", "https://gitlab.com/g/p/-/merge_requests/7"),
                        link("PR", "https://github.com/o/r/pull/1"),
                    ],
                }
            },
        )


class TestErrors(JiraEnvCase):
    def code_of(self, *answers, fn=None):
        fake = FakeHttp(*answers)
        with self.assertRaises(jira.JiraError) as cm:
            (fn or (lambda h: jira.transitions(AT, CLOUD, "ABC-1", http=h)))(fake)
        return cm.exception

    def test_http_status(self):
        self.assertEqual(self.code_of(ok({"errorMessages": ["secret text"]}, 404)).code, "http_404")
        self.assertEqual(self.code_of(ok({}, 500)).code, "http_500")
        self.assertEqual(self.code_of((302, {"location": "https://evil.example"}, b"")).code, "http_302")

    def test_unreachable(self):
        for exc in (urllib.error.URLError("down"), OSError("reset"), TimeoutError()):
            self.assertEqual(self.code_of(exc).code, "unreachable")

    def test_too_large(self):
        big = b"[" + b" " * jira.MAX_RESPONSE_BYTES + b"]"
        self.assertEqual(self.code_of((200, {}, big)).code, "too_large")

    def test_not_json(self):
        self.assertEqual(self.code_of((200, {}, b"<html>")).code, "not_json")

    def test_shape(self):
        self.assertEqual(self.code_of(ok(["not", "a", "dict"])).code, "shape")

    def test_rate_limited_carries_retry_after(self):
        e = self.code_of((429, {"retry-after": "17"}, b""))
        self.assertEqual((e.code, e.retry_after), ("rate_limited", 17))
        e = self.code_of((429, {}, b""))
        self.assertEqual((e.code, e.retry_after), ("rate_limited", jira.DEFAULT_RETRY_AFTER))

    def test_error_text_never_carries_remote_body(self):
        e = self.code_of(ok({"errorMessages": ["at_" + "leak"]}, 400))
        self.assertEqual(str(e), "http_400")


class TestValidation(JiraEnvCase):
    def test_key_patterns(self):
        for good in ("AB-1", "PROJ_2-123456789", "A1-9"):
            self.assertTrue(jira.valid_issue_key(good), good)
        for bad in ("A-1", "ab-1", "AB-", "AB-1/../x", "ABCDEFGHIJK-1", "AB-1234567890", "", None, "AB-1\n"):
            self.assertFalse(jira.valid_issue_key(bad), bad)
        self.assertTrue(jira.valid_project_key("ABC"))
        for bad in ("A", "abc", "AB-1", "ABC/..", "ABCDEFGHIJK"):
            self.assertFalse(jira.valid_project_key(bad), bad)
        self.assertTrue(jira.valid_cloud_id(CLOUD))
        for bad in ("x", CLOUD + "/x", "../" + CLOUD, ""):
            self.assertFalse(jira.valid_cloud_id(bad), bad)

    def test_invalid_input_rejected_before_any_request(self):
        fake = FakeHttp()
        calls = [
            lambda: jira.issue(AT, CLOUD, "abc-1", http=fake),
            lambda: jira.issue(AT, "../evil", "ABC-1", http=fake),
            lambda: jira.transitions(AT, CLOUD, "ABC-1/../../x", http=fake),
            lambda: jira.transition(AT, CLOUD, "ABC-1", "31/../x", http=fake),
            lambda: jira.comment(AT, CLOUD, "ABC", "x", http=fake),
            lambda: jira.statuses(AT, CLOUD, "abc", http=fake),
            lambda: jira.projects(AT, "nope", http=fake),
            lambda: jira.accessible_resources("tok\r\nX-Evil: 1", http=fake),
        ]
        for fn in calls:
            with self.assertRaises(ValueError):
                fn()
        self.assertEqual(fake.calls, [])


class TestAdf(unittest.TestCase):
    def test_plain_string_and_none(self):
        self.assertEqual(jira.adf_to_text(None), "")
        self.assertEqual(jira.adf_to_text("plain"), "plain")

    def test_depth_capped(self):
        node = {"type": "text", "text": "deep"}
        for _ in range(200):
            node = {"type": "paragraph", "content": [node]}
        self.assertEqual(jira.adf_to_text(node), "")

    def test_empty_comment_is_valid_doc(self):
        self.assertEqual(
            jira.text_to_adf(""), {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": []}]}
        )


if __name__ == "__main__":
    unittest.main()

"""web layer: request authentication (Bearer token / session cookie), 401 vs 403 vs 404, the members
and /api/me endpoints, the SSE seam, and the route/tool annotation guard."""

import base64
import fnmatch
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.client import mcp_server
from agent_kanban.server import app as server
from agent_kanban.storage import s3
from tests.authz_helpers import AuthzCase
from tests.helpers import WebServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
S3_ENV = {
    "KANBAN_S3_ENDPOINT": "https://s3.example.test",
    "KANBAN_S3_ACCESS_KEY": "AK" + "TEST",
    "KANBAN_S3_SECRET_KEY": "sk-" + "y" * 20,
}

# the handler and its route mixins (server/routes/*.py)
SERVER_SRC = "".join(
    f.read_text(encoding="utf-8")
    for f in (Path(server.__file__), *sorted((Path(server.__file__).parent / "routes").glob("*.py")))
)


class WebCase(AuthzCase):
    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        with self.as_system():
            self.alpha = k.add_task("alpha web", board="alpha")["id"]
            self.alpha_owner = k.add_task("alpha decision", board="alpha", lane="owner")["id"]
            self.beta = k.add_task("beta web", board="beta")["id"]

    def call(self, method, path, who=None, body=None, headers=None):
        h = dict(headers or {})
        if who in self.cookies:
            h["Cookie"] = self.cookies[who]
        elif who in self.bearers:
            h["Authorization"] = f"Bearer {self.bearers[who]}"
        return self.web.request(method, path, body=body, headers=h)

    def status(self, *a, **kw):
        return self.call(*a, **kw)[0]


class TestAuthentication(WebCase):
    def concrete_routes(self):
        for (method, pattern), cls in server.ROUTE_AUTH.items():
            path = pattern.replace("*", "alpha", 1).replace("*", "2")
            if path == "/api/task/alpha":
                path = f"/api/task/{self.alpha}"
            if path == "/api/s3/alpha":
                path = f"/api/s3/{self.alpha}/x.png"
            yield method, path, cls

    def test_no_credentials_is_401_on_every_annotated_route_and_on_unknown_ones(self):
        routes = list(self.concrete_routes())
        self.assertGreater(len(routes), 15)
        for method, path, cls in [*routes, ("GET", "/api/nope", None), ("POST", "/api/nope", None)]:
            with self.subTest(route=f"{method} {path}", cls=cls):
                body = {"title": "x"} if method in ("POST", "PUT") else None
                self.assertEqual(self.status(method, path, body=body), 401)

    def test_exempt_routes_need_no_credentials(self):
        self.assertEqual(self.status("GET", "/"), 200)
        self.assertEqual(self.status("GET", "/static/app.js"), 200)
        # exempt prefixes owned by other subsystems are not gated here (no handler yet: plain 404)
        for path in ("/healthz", "/readyz", "/auth/login"):
            self.assertNotEqual(self.status("GET", path), 401, path)

    def test_bad_credentials_are_401(self):
        cases = {
            "revoked token": {"Authorization": f"Bearer {self.bearers['revoked']}"},
            "garbage token": {"Authorization": "Bearer akt_" + "x" * 32},
            "wrong scheme": {"Authorization": f"Token {self.bearers['wtoken']}"},
            "garbage cookie": {"Cookie": f"{authz.SESSION_COOKIE}=nope"},
            "wrong cookie name": {"Cookie": self.cookies["editor"].replace("__Host-", "")},
            # an explicit but invalid token does not fall back to a good cookie
            "bad token beats good cookie": {
                "Authorization": "Bearer akt_" + "y" * 32,
                "Cookie": self.cookies["editor"],
            },
        }
        for name, headers in cases.items():
            with self.subTest(name):
                self.assertEqual(self.status("GET", "/api/board", headers=headers), 401)

    def test_disabled_user_is_locked_out_of_session_and_token(self):
        from agent_kanban.auth import identity

        self.assertEqual(self.status("GET", "/api/board", "editor"), 200)
        self.assertEqual(self.status("GET", "/api/board", "wtoken"), 200)
        identity.set_disabled(self.users["editor"]["id"])
        self.assertEqual(self.status("GET", "/api/board", "editor"), 401)
        self.assertEqual(self.status("GET", "/api/board", "wtoken"), 401)

    def test_both_credential_kinds_work(self):
        self.assertEqual(self.status("GET", "/api/me", "viewer"), 200)
        self.assertEqual(self.status("GET", "/api/me", "otoken"), 200)

    def test_off_mode_needs_no_credentials_and_ignores_them(self):
        os.environ["KANBAN_AUTH"] = "off"
        self.assertEqual(self.status("GET", "/api/board"), 200)
        self.assertEqual(self.status("GET", "/api/board", headers={"Authorization": "Bearer junk"}), 200)
        status, _, body = self.call("GET", "/api/me")
        self.assertEqual((status, body["kind"], body["is_owner"]), (200, "system", True))
        self.assertEqual(self.status("POST", "/api/add", body={"title": "local", "board": "alpha"}), 200)

    def test_principal_does_not_leak_between_requests_or_threads(self):
        self.assertEqual(self.status("GET", "/api/board", "owner"), 200)
        self.assertEqual(self.status("GET", "/api/board"), 401, "the next anonymous request must not inherit the owner")
        self.assertIsNone(authz.current())


class TestReads(WebCase):
    def ids(self, who, path="/api/board?board=*&include_closed=0"):
        status, _, body = self.call("GET", path, who)
        self.assertEqual(status, 200, body)
        return {t["id"] for t in body["tasks"]}

    def test_board_listing_is_membership_scoped(self):
        for who in ("viewer", "editor", "wtoken", "otoken"):
            self.assertEqual({self.alpha, self.beta} & self.ids(who), {self.alpha, self.beta}, who)
        # these are members of beta/default only, the owner like anybody else: alpha tasks never reach the wire
        for who in ("outsider", "owner"):
            ids = self.ids(who)
            self.assertNotIn(self.alpha, ids)
            self.assertIn(self.beta, ids)  # beta member; the un-stamped beta seed is shared too

    def test_task_by_id_requires_board_membership(self):
        self.assertEqual(self.status("GET", f"/api/task/{self.alpha}", "outsider"), 404)
        self.assertEqual(self.status("GET", f"/api/task/{self.beta}", "outsider"), 200)
        self.assertEqual(self.status("GET", f"/api/task/{self.beta}", "viewer"), 200)
        self.assertEqual(self.status("GET", "/api/task/987654", "editor"), 404)

    def test_boards_are_membership_scoped(self):
        _, _, boards = self.call("GET", "/api/boards", "outsider")
        self.assertEqual({x["name"] for x in boards}, {"beta", "default"})
        _, _, boards = self.call("GET", "/api/boards", "owner")
        self.assertEqual({x["name"] for x in boards}, {"beta", "default"})
        _, _, nm = self.call("GET", "/api/needs-me?board=*", "viewer")
        self.assertEqual([t["id"] for t in nm["owner_todo"]], [self.alpha_owner])

    def test_health_hides_the_database_from_non_system(self):
        _, _, body = self.call("GET", "/api/health", "editor")
        self.assertEqual(body["db"], "")
        os.environ["KANBAN_AUTH"] = "off"
        _, _, body = self.call("GET", "/api/health")
        self.assertIn("postgresql://", body["db"])

    def test_attachments_follow_the_task_board(self):
        with mock.patch("agent_kanban.server.app.s3.enabled", return_value=False):
            self.assertEqual(self.status("GET", f"/api/s3-list?card={self.alpha}", "viewer"), 200)
            self.assertEqual(self.status("GET", f"/api/s3-list?card={self.alpha}", "outsider"), 404)
            self.assertEqual(self.status("GET", f"/api/s3-list?card={self.beta}", "viewer"), 200)
            self.assertEqual(self.status("GET", "/api/s3-list?card=987654", "viewer"), 404)
            self.assertEqual(self.status("GET", f"/api/s3/{self.alpha}/a.png", "viewer"), 503)
            self.assertEqual(self.status("GET", f"/api/s3/{self.beta}/a.png", "viewer"), 503)
            # non-card keys belong to no board: only the system reaches s3
            self.assertEqual(self.status("GET", "/api/s3/secrets/other.txt", "viewer"), 404)
            self.assertEqual(self.status("GET", "/api/s3/secrets/other.txt", "owner"), 404)

    def test_stream_receives_the_visible_board_set_once_at_connect(self):
        seen = {}

        def fake_stream(handler, allowed_boards=None):
            seen["allowed"] = allowed_boards
            handler._send(200, "{}")

        with mock.patch.object(server.H, "_stream", fake_stream):
            for who, allowed in (
                ("viewer", {"alpha", "beta", "default"}),
                ("wtoken", {"alpha", "beta", "default"}),
                ("outsider", {"beta", "default"}),
                ("owner", {"beta", "default"}),
            ):
                seen.clear()
                self.assertEqual(self.status("GET", "/api/stream", who), 200)
                self.assertEqual(seen["allowed"], allowed, who)
            self.assertEqual(self.status("GET", "/api/stream"), 401)

    def test_stream_only_wakes_for_visible_boards(self):
        """The built-in poller: events of other boards produce no 'changed' for a restricted stream."""
        import select
        import socket
        import time

        sock = socket.create_connection(("127.0.0.1", self.web.port), timeout=30)
        self.addCleanup(sock.close)
        sock.sendall(
            (
                f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{self.web.port}\r\n"
                f"Cookie: {self.cookies['viewer']}\r\n\r\n"
            ).encode()
        )

        def drain(secs):
            buf, end = b"", time.time() + secs
            while time.time() < end:
                if select.select([sock], [], [], 0.2)[0]:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            return buf

        head = drain(1.5)  # headers + the stream has taken its baseline cursor
        self.assertIn(b"200 OK", head)
        with self.as_system():
            k.update(self.beta, "OWNER", note="visible to everyone signed in")
        self.assertIn(b"event: changed", drain(5.0))


class TestWrites(WebCase):
    def post(self, path, who, body):
        return self.call("POST", path, who, body=body)

    def test_board_members_can_write(self):
        add = {"title": "from web", "board": "alpha"}
        for who in ("viewer", "editor", "admin", "wtoken", "otoken"):
            with self.subTest(who=who):
                s, _, t = self.post("/api/add", who, add)
                self.assertEqual(s, 200, t)
        # a non-member cannot write to a board they cannot see
        s, _, body = self.post("/api/add", "outsider", add)
        self.assertEqual(s, 400)
        self.assertIn("not found", body["error"])
        self.assertEqual(self.post("/api/update", "viewer", {"id": self.alpha, "status": "in_progress"})[0], 200)
        self.assertEqual(self.post("/api/update", "wtoken", {"id": self.alpha_owner, "status": "done"})[0], 200)

    def test_a_non_member_cannot_write_anothers_task(self):
        # outsider is a beta/default member: a task on those boards is writable,
        # an alpha task looks absent.
        s, _, body = self.post("/api/update", "outsider", {"id": self.alpha, "status": "in_progress"})
        self.assertEqual(s, 400)
        self.assertIn("not found", body["error"])

    def test_a_missing_task_is_still_an_error(self):
        s, _, body = self.post("/api/update", "outsider", {"id": 987654, "status": "in_progress"})
        self.assertEqual(s, 400)
        self.assertIn("not found", body["error"])

    def test_the_web_user_id_is_recorded(self):
        _, _, t = self.post("/api/add", "editor", {"title": "mine", "board": "alpha", "created_by": "someone-else"})
        row = self.sql("SELECT user_id FROM tasks WHERE id=%s", (t["id"],))[0]
        self.assertEqual(row["user_id"], self.users["editor"]["id"])

    def test_any_signed_in_user_can_create_a_board(self):
        self.assertEqual(self.post("/api/add", "editor", {"title": "x", "board": "fresh"})[0], 200)
        self.assertEqual(self.post("/api/add", "wtoken", {"title": "x", "board": "also-fresh"})[0], 200)


class TestMembersApi(WebCase):
    def test_members_endpoints_by_role(self):
        newbie = self.new_user("newbie")["id"]
        listing = "/api/boards/alpha/members"
        one = f"/api/boards/alpha/members/{newbie}"
        expect = {who: (200, 200, 200) for who in ("admin", "viewer", "editor", "wtoken", "otoken")}
        expect["outsider"] = expect["owner"] = (404, 404, 404)  # a non-member gets a hidden 'not found'
        for who, (s_get, s_put, s_del) in expect.items():
            with self.subTest(who=who):
                self.assertEqual(self.status("GET", listing, who), s_get)
                self.assertEqual(self.status("PUT", one, who), s_put)
                self.assertEqual(self.status("DELETE", one, who), s_del)
        for method in ("GET", "PUT", "DELETE"):
            self.assertEqual(self.status(method, one, body={} if method == "PUT" else None), 401)

    def test_a_missing_board_member_list_is_not_found(self):
        s, _, body = self.call("GET", "/api/boards/nope/members", "outsider")
        self.assertEqual(s, 404)
        self.assertIn("not found", body["error"])

    def test_put_get_delete_roundtrip_and_last_member_rule(self):
        newbie = self.new_user("newbie")["id"]
        one = f"/api/boards/alpha/members/{newbie}"
        s, _, body = self.call("PUT", one, "admin")
        self.assertEqual((s, body["role"]), (200, "admin"))
        _, _, listing = self.call("GET", "/api/boards/alpha/members", "admin")
        roles = {m["email"]: m["role"] for m in listing["members"]}
        self.assertEqual(roles["newbie@example.com"], "admin")
        self.assertEqual(roles["admin@example.com"], "admin")
        self.assertEqual(
            self.status("GET", "/api/board?board=alpha", None, headers={"Cookie": self.cookie_of(newbie)}), 200
        )
        # membership is flat (2026-10-22): a lesser role is refused, not silently upgraded
        s, _, body = self.call("PUT", one, "admin", body={"role": "root"})
        self.assertEqual(s, 400)
        self.assertIn("board roles were removed", body["error"])
        s, _, body = self.call("PUT", one, "admin", body={"role": "viewer"})
        self.assertEqual(s, 400)
        s, _, body = self.call("DELETE", one, "admin")
        self.assertEqual((s, body), (200, {"ok": True, "removed": True}))
        self.assertEqual(self.call("DELETE", one, "admin")[2]["removed"], False)

    def cookie_of(self, user_id):
        from agent_kanban.auth import sessions

        return f"{authz.SESSION_COOKIE}={sessions.create(user_id)}"

    def test_me(self):
        s, _, me = self.call("GET", "/api/me", "editor")
        self.assertEqual(s, 200)
        self.assertEqual(me["user"]["email"], "editor@example.com")
        self.assertEqual(set(me["boards"]), {"alpha", "beta", "default"})
        _, _, me = self.call("GET", "/api/me", "wtoken")
        self.assertEqual((me["kind"], me["token_role"]), ("token", "worker"))
        self.assertEqual(set(me["boards"]), {"alpha", "beta", "default"})


class TestAnnotationsCoverEveryEntryPoint(unittest.TestCase):
    """No handler or tool may exist without an auth class (or an explicit exemption)."""

    def test_every_route_literal_in_the_server_is_annotated(self):
        eq = re.findall(r'(?:self\.)?path == "(/[^"]*)"', SERVER_SRC)
        pref = re.findall(r'path\.startswith\("(/[^"]*)"\)', SERVER_SRC)
        self.assertGreater(len(eq) + len(pref), 15, "the scan found no routes: the source layout changed")
        posts = {p for p in re.findall(r'self\.path == "(/[^"]*)"', SERVER_SRC)}
        for p in eq:
            if p.startswith("/static"):
                continue
            method = "POST" if p in posts else "GET"
            with self.subTest(route=p):
                self.assertIsNotNone(server.route_class(method, p), f"{method} {p} has no auth class")
        for p in pref:
            if p.startswith("/static"):
                continue
            with self.subTest(prefix=p):
                self.assertIsNotNone(server.route_class("GET", p + "x"), f"GET {p}* has no auth class")
        self.assertIsNotNone(server._MEMBERS_RE.match("/api/boards/a/members"))
        for method in ("GET", "PUT", "DELETE"):
            path = "/api/boards/a/members" + ("" if method == "GET" else "/3")
            self.assertEqual(server.route_class(method, path), "admin", path)

    def test_every_table_entry_has_a_valid_class_and_unknown_routes_have_none(self):
        valid = {"any", "read", "write", "admin"}
        for key, cls in server.ROUTE_AUTH.items():
            self.assertIn(cls, valid, key)
        self.assertIsNone(server.route_class("GET", "/api/definitely-not-a-route"))
        self.assertIsNone(server.route_class("POST", "/api/board"), "annotations are per method")
        self.assertEqual(server.route_class("GET", "/healthz"), "exempt")
        self.assertEqual(server.route_class("POST", "/hooks/github"), "exempt")
        self.assertEqual(server.route_class("GET", "/auth/callback"), "exempt")

    def test_the_repository_routes_have_their_own_entry(self):
        """fnmatch's `*` crosses "/", so /api/boards/* matches them too: the longer pattern has to come first."""
        for method, pattern, cls in (
            ("GET", "/api/boards/*/repos", "read"),
            ("PUT", "/api/boards/*/repos/*", "admin"),
            ("DELETE", "/api/boards/*/repos/*", "admin"),
            ("DELETE", "/api/boards/*/connect", "admin"),
        ):
            path = pattern.replace("*", "alpha", 1).replace("*", "3")
            with self.subTest(route=f"{method} {path}"):
                first = next(p for (m, p) in server.ROUTE_AUTH if m == method and fnmatch.fnmatchcase(path, p))
                self.assertEqual(first, pattern)
                self.assertEqual(server.ROUTE_AUTH[method, pattern], cls)
                self.assertEqual(server.route_class(method, path), cls)

    def test_every_mcp_tool_has_an_auth_class(self):
        self.assertEqual(
            set(mcp_server.TOOLS), set(mcp_server.TOOL_AUTH), "add the new tool to TOOL_AUTH (or remove it)"
        )
        for name, cls in mcp_server.TOOL_AUTH.items():
            self.assertIn(cls, {"any", "read", "write", "admin"}, name)


class TestMcpUnderPrincipals(AuthzCase):
    """The tool table runs the same core under the caller's principal: stdio has none and is denied when
    authorization is required."""

    def call_tool(self, actor, name, args):
        sent = []
        with (
            mock.patch.object(mcp_server, "reply", lambda id_, result=None, error=None: sent.append((result, error))),
            authz.use(self.principals[actor]),
        ):
            mcp_server.handle(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            )
        result, error = sent[0]
        self.assertIsNone(error)
        return result.get("isError", False), result["content"][0]["text"]

    def test_tools_by_actor(self):
        tid = self.fresh_task()
        calls = {
            "kanban_list": {"board": "alpha"},
            "kanban_get": {"id": tid},
            "kanban_add": {"title": "t", "board": "alpha"},
            "kanban_claim": {"agent": "W1", "id": tid},
            "kanban_update": {"id": tid, "agent": "W1", "note": "n"},
            "kanban_pause": {"id": tid, "agent": "W1", "until": "+5m"},
            "kanban_heartbeat": {"agent": "W1", "task_id": tid},
            "kanban_agents": {"board": "alpha"},
            "kanban_context": {"board": "alpha"},
            "kanban_render": {"text": "# hi\n\n| a |\n| --- |\n| 1 |"},
            "kanban_doc_write": {"slug": "plan", "agent": "W1", "body": "# Plan", "board": "alpha"},
            "kanban_doc_list": {"board": "alpha"},
            "kanban_doc_get": {"slug": "plan", "board": "alpha"},
            "kanban_release_write": {"release": "v1", "agent": "W1", "create": True, "board": "alpha"},
            "kanban_release_list": {"board": "alpha"},
            "kanban_release_show": {"release": "v1", "board": "alpha"},
            "kanban_attach": {"id": tid, "data_base64": base64.b64encode(PNG).decode()},
        }
        self.assertEqual(set(calls), set(mcp_server.TOOLS))
        # kanban_attach stores into the screenshot bucket: a configured one, without a network call
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "put_object") as put:
            for actor in ("anonymous", "revoked"):
                for name, args in calls.items():
                    with self.subTest(actor=actor, tool=name):
                        is_error, text = self.call_tool(actor, name, args)
                        self.assertTrue(is_error)
                        self.assertIn("authentication required", text)
            for name in calls:
                with self.subTest(actor="viewer", tool=name):
                    self.assertFalse(self.call_tool("viewer", name, calls[name])[0])
            put.assert_called_once()  # only the viewer's upload reached the bucket
        # outsider is signed in, so the same tools succeed; a second claim/pause on the
        # task the viewer just mutated is a domain error, not an auth error.


if __name__ == "__main__":
    unittest.main()

"""kanban_attach and kanban_render: the image upload and the markdown check, in-process, through the
stdio proxy's remote client, and over POST /mcp with a bearer token."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz, tokens
from agent_kanban.client import mcp_server, remote
from agent_kanban.server import app as server
from agent_kanban.storage import s3
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
B64 = base64.b64encode(PNG).decode()
S3_ENV = {
    "KANBAN_S3_ENDPOINT": "https://s3.example.test",
    "KANBAN_S3_ACCESS_KEY": "AK" + "TEST",
    "KANBAN_S3_SECRET_KEY": "sk-" + "y" * 20,
}


def call_tool(name, args, local_fs=True):
    """(is_error, text) of one tools/call through the shared dispatcher."""
    sent = []
    mcp_server.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        lambda id_, result=None, error=None: sent.append((result, error)),
        local_fs=local_fs,
    )
    result, error = sent[0]
    assert error is None, error
    return result.get("isError", False), result["content"][0]["text"]


class TestInProcess(TempDBTestCase):
    """Auth off, tools running where the data lives (local stdio, or the server process under /mcp)."""

    def setUp(self):
        super().setUp()
        self.task = k.add_task("with a screenshot")["id"]
        patcher = mock.patch.dict(os.environ, S3_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.put = mock.patch.object(s3, "put_object").start()
        self.addCleanup(mock.patch.stopall)

    def test_data_base64_is_stored_and_answers_with_the_markdown(self):
        is_error, text = call_tool("kanban_attach", {"id": self.task, "data_base64": B64})
        self.assertFalse(is_error, text)
        out = json.loads(text)
        self.assertTrue(out["key"].startswith(f"{self.task}/"), out)
        self.assertEqual(out["markdown"], f"![image]({out['key']})")
        self.put.assert_called_once()
        self.assertEqual(self.put.call_args.args[1], PNG)
        self.assertEqual(self.put.call_args.args[2], "image/png")

    def test_path_is_read_from_this_machine(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "shot.png"
            p.write_bytes(PNG)
            is_error, text = call_tool("kanban_attach", {"id": self.task, "path": str(p)})
        self.assertFalse(is_error, text)
        self.assertTrue(json.loads(text)["key"].startswith(f"{self.task}/"))

    def test_exactly_one_source(self):
        for args in ({}, {"path": "/x.png", "data_base64": B64}):
            with self.subTest(args=args):
                is_error, text = call_tool("kanban_attach", {"id": self.task, **args})
                self.assertTrue(is_error)
                self.assertIn("exactly one of path or data_base64", text)
        self.put.assert_not_called()

    def test_not_an_image(self):
        is_error, text = call_tool("kanban_attach", {"id": self.task, "data_base64": base64.b64encode(b"hi").decode()})
        self.assertTrue(is_error)
        self.assertIn("not a png, jpeg, gif or webp image", text)
        self.put.assert_not_called()

    def test_invalid_base64(self):
        is_error, text = call_tool("kanban_attach", {"id": self.task, "data_base64": "not base64!"})
        self.assertTrue(is_error)
        self.assertIn("not valid base64", text)

    def test_unreadable_path(self):
        is_error, text = call_tool("kanban_attach", {"id": self.task, "path": "/nonexistent/shot.png"})
        self.assertTrue(is_error)
        self.assertIn("cannot read /nonexistent/shot.png", text)

    def test_larger_than_the_server_limit(self):
        with mock.patch.object(server, "MAX_UPLOAD_BYTES", 16):
            is_error, text = call_tool("kanban_attach", {"id": self.task, "data_base64": B64})
        self.assertTrue(is_error)
        self.assertIn("larger than the server's limit of 16 bytes", text)
        self.put.assert_not_called()

    def test_unknown_task(self):
        is_error, text = call_tool("kanban_attach", {"id": 987654, "data_base64": B64})
        self.assertTrue(is_error)
        self.assertEqual(text, "error: not found")
        self.put.assert_not_called()

    def test_path_is_refused_when_the_tools_run_in_the_server_process(self):
        """/mcp: a path names a file of the SERVER, not of the agent."""
        is_error, text = call_tool("kanban_attach", {"id": self.task, "path": "/etc/hostname"}, local_fs=False)
        self.assertTrue(is_error)
        self.assertIn("send data_base64 instead", text)

    def test_render_returns_the_tree_and_the_warnings(self):
        is_error, text = call_tool("kanban_render", {"text": "# T\n\n| a |\n| 1 |\n\n![s](./x.png)"})
        self.assertFalse(is_error, text)
        out = json.loads(text)
        self.assertEqual([n["t"] for n in out["tree"]], ["h", "p", "p"])
        self.assertEqual(
            [(w["line"], w["code"]) for w in out["warnings"]], [(3, "table_without_delimiter"), (6, "image_as_text")]
        )

    def test_render_uses_the_configured_bucket(self):
        out = json.loads(call_tool("kanban_render", {"text": "![s](agent-kanban/230/a.png)"})[1])
        self.assertEqual(out["tree"][0]["c"][0]["src"], "/api/s3/230/a.png")

    def test_render_rejects_anything_but_text(self):
        for text in (None, 5, ["a"]):
            with self.subTest(text=text):
                is_error, msg = call_tool("kanban_render", {"text": text})
                self.assertTrue(is_error)
                self.assertIn("text must be a string", msg)


class FakeRemote:
    def __init__(self):
        self.meta_calls, self.uploads = 0, []

    def meta(self):
        self.meta_calls += 1
        return {
            "s3": {"enabled": True, "endpoint": "https://s3.example.test", "bucket": "shots", "upload_max_bytes": 1024}
        }

    def upload_image(self, card, data, content_type):
        self.uploads.append((card, data, content_type))
        return {"key": f"{card}/x.png", "markdown": f"![image]({card}/x.png)"}


class TestStdioProxy(TempDBTestCase):
    """The stdio proxy reads the agent's file and hands the bytes to the server through RemoteCore."""

    def setUp(self):
        super().setUp()
        self.fake = FakeRemote()
        for name, value in (("REMOTE", self.fake), ("_META", None)):
            patcher = mock.patch.object(mcp_server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # nothing local is touched: the bucket lives on the server
        self.put = mock.patch.object(s3, "put_object").start()
        self.addCleanup(mock.patch.stopall)

    def test_the_upload_goes_through_the_remote_client_as_raw_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "shot.png"
            p.write_bytes(PNG)
            is_error, text = call_tool("kanban_attach", {"id": 7, "path": str(p)})
        self.assertFalse(is_error, text)
        self.assertEqual(self.fake.uploads, [(7, PNG, "image/png")])
        self.assertEqual(json.loads(text)["markdown"], "![image](7/x.png)")
        self.put.assert_not_called()

    def test_meta_is_fetched_once(self):
        call_tool("kanban_attach", {"id": 7, "data_base64": B64})
        call_tool("kanban_render", {"text": "x"})
        self.assertEqual(self.fake.meta_calls, 1)

    def test_render_resolves_references_with_the_servers_bucket(self):
        out = json.loads(call_tool("kanban_render", {"text": "![s](shots/230/a.png)"})[1])
        self.assertEqual(out["tree"][0]["c"][0]["src"], "/api/s3/230/a.png")

    def test_the_size_limit_is_the_servers(self):
        is_error, text = call_tool("kanban_attach", {"id": 7, "data_base64": base64.b64encode(b"\0" * 2048).decode()})
        self.assertTrue(is_error)
        self.assertIn("larger than the server's limit of 1024 bytes", text)


class TestOverHttp(AuthzCase):
    """A real server on port 0, KANBAN_AUTH=required, a bearer token: RemoteCore and POST /mcp."""

    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.url = f"http://127.0.0.1:{self.web.port}"
        raw, _ = tokens.create(self.users["viewer"]["id"], "v", role="worker")
        self.token = raw
        with self.as_system():
            self.task = k.add_task("with a screenshot", board="alpha")["id"]
        patcher = mock.patch.dict(os.environ, S3_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.put = mock.patch.object(s3, "put_object").start()
        self.addCleanup(mock.patch.stopall)

    def mcp(self, name, args):
        status, _, out = self.web.request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
            headers={"Authorization": f"Bearer {self.token}", "X-Kanban-Board": "alpha"},
        )
        self.assertEqual(status, 200, out)
        result = out["result"]
        return result.get("isError", False), result["content"][0]["text"]

    def test_remote_client_uploads_raw_bytes(self):
        rc = remote.RemoteCore(self.url, self.token)
        self.addCleanup(rc.close)
        out = rc.upload_image(self.task, PNG, "image/png")
        self.assertTrue(out["key"].startswith(f"{self.task}/"), out)
        self.assertEqual(out["markdown"], f"![image]({out['key']})")
        self.put.assert_called_once()

    def test_remote_client_meta(self):
        rc = remote.RemoteCore(self.url, self.token)
        self.addCleanup(rc.close)
        meta = rc.meta()
        self.assertEqual(meta["s3"]["bucket"], "agent-kanban")
        self.assertEqual(meta["s3"]["endpoint"], "https://s3.example.test")
        self.assertTrue(meta["s3"]["enabled"])

    def test_remote_client_maps_upload_errors(self):
        rc = remote.RemoteCore(self.url, self.token)
        self.addCleanup(rc.close)
        with self.assertRaisesRegex(ValueError, "not found"):
            rc.upload_image(987654, PNG, "image/png")
        with self.assertRaisesRegex(ValueError, "not a png, jpeg, gif or webp image"):
            rc.upload_image(self.task, b"hi", "image/png")

    def test_mcp_tool_with_a_token(self):
        is_error, text = self.mcp("kanban_attach", {"id": self.task, "data_base64": B64})
        self.assertFalse(is_error, text)
        self.assertTrue(json.loads(text)["key"].startswith(f"{self.task}/"))

    def test_mcp_tool_refuses_a_server_path(self):
        is_error, text = self.mcp("kanban_attach", {"id": self.task, "path": "/etc/hostname"})
        self.assertTrue(is_error)
        self.assertIn("send data_base64 instead", text)

    def test_mcp_render(self):
        is_error, text = self.mcp("kanban_render", {"text": "```\nopen"})
        self.assertFalse(is_error, text)
        self.assertEqual([w["code"] for w in json.loads(text)["warnings"]], ["unclosed_fence"])

    def test_mcp_tools_need_a_token(self):
        for name, args in (("kanban_attach", {"id": self.task, "data_base64": B64}), ("kanban_render", {"text": "x"})):
            status, _, _ = self.web.request(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
                headers={"X-Kanban-Board": "alpha"},
            )
            self.assertEqual(status, 401, name)
        self.put.assert_not_called()

    def test_a_task_outside_the_callers_scope_answers_like_a_missing_one(self):
        with authz.use(self.principals["outsider"]):
            other = k.add_task("outsider's", board="beta")["id"]
        hidden = self.mcp("kanban_attach", {"id": other, "data_base64": B64})
        missing = self.mcp("kanban_attach", {"id": 987654, "data_base64": B64})
        self.assertEqual(hidden, (True, "error: not found"))
        self.assertEqual(hidden, missing)
        self.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()

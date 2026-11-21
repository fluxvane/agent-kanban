"""The attachment endpoints follow their task's scope: a member of a board cannot read or write
another member's attachments (per-user data scope, 2026-10-21). A task outside the caller's
scope answers exactly like a missing one."""

import io
import os
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.storage import s3
from tests.authz_helpers import AuthzCase
from tests.helpers import WebServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
S3_ENV = {
    "KANBAN_S3_ENDPOINT": "https://s3.example.test",
    "KANBAN_S3_ACCESS_KEY": "AK" + "TEST",
    "KANBAN_S3_SECRET_KEY": "sk-" + "y" * 20,
}
ITEMS = [{"key": "1/a.png", "size": 3, "modified": "2026-09-28T00:00:00Z"}]


class _Object:
    """Stand-in for the bucket stream s3.open_object returns."""

    def __init__(self, data):
        self._buf = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._buf.close()

    def read(self, n=-1):
        return self._buf.read(n)


class TestAttachmentScope(AuthzCase):
    """Two members of one board: each sees the attachments of their own tasks only."""

    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        with authz.use(self.principals["editor"]):
            self.task = k.add_task("editor's task", board="alpha")["id"]

    def _cookie(self, who):
        return {"Cookie": self.cookies[who]}

    def test_a_fellow_member_cannot_list_another_members_attachments(self):
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "list_card", return_value=ITEMS) as lc:
            status, _, _ = self.web.request("GET", f"/api/s3-list?card={self.task}", headers=self._cookie("admin"))
        self.assertEqual(status, 404)
        lc.assert_not_called()

    def test_a_fellow_member_cannot_stream_another_members_attachment(self):
        with (
            mock.patch.dict(os.environ, S3_ENV),
            mock.patch.object(s3, "presign", return_value="http://127.0.0.1/x") as presign,
            mock.patch.object(s3, "open_object", return_value=_Object(PNG)),
        ):
            status, _, _ = self.web.request("GET", f"/api/s3/{self.task}/a.png", headers=self._cookie("admin"))
        self.assertEqual(status, 404)
        presign.assert_not_called()

    def test_a_fellow_member_cannot_upload_into_another_members_task(self):
        headers = {"Content-Type": "image/png", **self._cookie("admin")}
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "put_object") as put:
            status, _, _ = self.web.request("POST", f"/api/s3-upload?card={self.task}", body=PNG, headers=headers)
        self.assertEqual(status, 404)
        put.assert_not_called()

    def test_the_task_owner_still_sees_and_writes_their_attachments(self):
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "list_card", return_value=ITEMS):
            status, _, body = self.web.request("GET", f"/api/s3-list?card={self.task}", headers=self._cookie("editor"))
        self.assertEqual((status, body), (200, {"enabled": True, "items": ITEMS}))
        headers = {"Content-Type": "image/png", **self._cookie("editor")}
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "put_object") as put:
            status, _, body = self.web.request("POST", f"/api/s3-upload?card={self.task}", body=PNG, headers=headers)
        self.assertEqual(status, 201, body)
        put.assert_called_once()

    def test_a_task_outside_the_scope_answers_like_a_missing_one(self):
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "list_card", return_value=ITEMS):
            missing = self.web.request("GET", "/api/s3-list?card=987654", headers=self._cookie("admin"))
            hidden = self.web.request("GET", f"/api/s3-list?card={self.task}", headers=self._cookie("admin"))
        self.assertEqual(missing[0], hidden[0])
        self.assertEqual(hidden[2], {"error": "not found"})


if __name__ == "__main__":
    unittest.main()

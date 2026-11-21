"""scripts/smoke.py: the deployment smoke test passes against a properly configured server and fails
loudly against a misconfigured one."""

import contextlib
import importlib.util
import io
import os
from pathlib import Path
from unittest import mock

from tests.helpers import WebServer
from tests.test_login import LoginCase

_spec = importlib.util.spec_from_file_location("smoke", Path(__file__).resolve().parents[1] / "scripts" / "smoke.py")
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


def run(url, token=None):
    out = io.StringIO()
    env = {"KANBAN_TOKEN": token} if token else {}
    with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
        code = smoke.main([url])
    return code, out.getvalue()


class TestSmoke(LoginCase):
    def test_a_configured_server_passes_every_check(self):
        code, out = run(self.public_url, token=self.bearers["wtoken"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("PASS  token authenticates", out)
        self.assertIn("PASS  MCP OAuth sign-in", out)
        self.assertNotIn(self.bearers["wtoken"], out)

    def test_auth_off_and_a_bad_token_fail(self):
        os.environ["KANBAN_AUTH"] = "off"
        code, out = run(self.public_url, token="akt_" + "x" * 40)
        self.assertEqual(code, 1)
        self.assertIn("FAIL  KANBAN_AUTH=required", out)
        self.assertIn("FAIL  MCP OAuth sign-in", out)
        self.assertIn("FAIL  token authenticates", out)

    def test_something_that_is_not_the_app_fails_the_first_checks(self):
        with WebServer() as other:  # same app, but probe a path prefix nobody serves
            code, out = run(f"http://127.0.0.1:{other.port}/nothing-here")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  healthz served by the app", out)

    def test_usage(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(smoke.main([]), 2)
            self.assertEqual(smoke.main(["kanban.example.com"]), 2)

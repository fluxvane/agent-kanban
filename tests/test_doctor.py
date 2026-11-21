"""doctor checks D01-D09 with injected fakes."""

import base64
import io
import json
import os
import time
import unittest
from contextlib import redirect_stdout

from agent_kanban import __version__
from agent_kanban import core as k
from agent_kanban.client import doctor
from agent_kanban.storage import db as _db
from tests.helpers import TempDBTestCase, create_schema, drop_schema

D09_K1 = base64.urlsafe_b64encode(bytes([1]) * 32).decode().rstrip("=")


class FakeRunner:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def run(self, cmd):
        self.calls.append(list(cmd))
        key = " ".join(cmd)
        for pat, res in self.responses.items():
            if pat in key:
                return res
        return 1, "", ""


def fake_http(payload=None, error=None):
    def _get(url, timeout=2):
        if error:
            raise error
        return payload

    return _get


class TestDoctor(TempDBTestCase):
    def test_d01_python_ok(self):
        r = doctor.check_python()
        self.assertEqual(r["id"], "D01")
        self.assertEqual(r["status"], "ok")

    def test_d02_clean_db_ok(self):
        k.list_tasks()  # create + migrate
        r = doctor.check_db()
        self.assertEqual(r["status"], "ok")
        self.assertIn(f"schema_version={_db.LATEST_SCHEMA}", r["message"])
        self.assertNotIn("password", r["message"])

    def test_d02_empty_schema_warns(self):
        self._empty_schema()
        r = doctor.check_db()
        self.assertEqual(r["status"], "warn")
        self.assertIn("migrate", r["message"])

    def test_d02_old_schema_warns(self):
        k.list_tasks()
        with k._session(write=True) as c:
            c.execute("DELETE FROM schema_version WHERE version > (SELECT MIN(version) FROM schema_version)")
            c.execute("UPDATE schema_version SET version=1")
        r = doctor.check_db()
        self.assertEqual(r["status"], "warn")
        self.assertIn("schema_version=1", r["message"])

    def test_d03_server_down_warns(self):
        r = doctor.check_server(18765, http=fake_http(error=OSError("refused")))
        self.assertEqual(r["status"], "warn")

    def test_d03_version_mismatch_warns(self):
        r = doctor.check_server(18765, http=fake_http({"version": "0.0.0", "db": _db.describe()}))
        self.assertEqual(r["status"], "warn")

    def test_d04_launchd_loaded_ok(self):
        r = FakeRunner(responses={f"gui/{os.getuid()}/{doctor.service.LABEL}": (0, "state = running\npid = 123", "")})
        res = doctor.check_launchd(r)
        self.assertEqual(res["status"], "ok")
        self.assertIn("pid=123", res["message"])

    def test_d04_launchd_not_loaded_warns(self):
        self.assertEqual(doctor.check_launchd(FakeRunner())["status"], "warn")

    def test_d04_systemd_active_ok(self):
        r = FakeRunner(
            responses={
                "is-active": (0, "active\n", ""),
                "MainPID": (0, "4242\n", ""),
            }
        )
        res = doctor.check_systemd(r)
        self.assertEqual(res["status"], "ok")
        self.assertIn("pid=4242", res["message"])

    def test_d04_systemd_inactive_warns(self):
        r = FakeRunner(responses={"is-active": (3, "inactive\n", "")})
        res = doctor.check_systemd(r)
        self.assertEqual(res["status"], "warn")
        self.assertIn("inactive", res["message"])

    def test_d04_systemd_missing_binary_warns(self):
        class NoSystemctl(FakeRunner):
            def run(self, cmd):
                raise FileNotFoundError("systemctl")

        res = doctor.check_systemd(NoSystemctl())
        self.assertEqual(res["status"], "warn")
        self.assertIn("systemctl not found", res["message"])

    def test_d04_dispatch_linux(self):
        import unittest.mock

        with unittest.mock.patch.object(doctor.sys, "platform", "linux"):
            r = FakeRunner(responses={"is-active": (0, "active\n", ""), "MainPID": (0, "1\n", "")})
            res = doctor.check_service(r)
        self.assertEqual(res["status"], "ok")

    def test_d04_dispatch_unsupported_warns(self):
        import unittest.mock

        with unittest.mock.patch.object(doctor.sys, "platform", "win32"):
            res = doctor.check_service(FakeRunner())
        self.assertEqual(res["status"], "warn")

    def test_d05_registration_does_not_leak_other_config(self):
        home = os.path.join(self._tmpdir, "home2")
        os.makedirs(home)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump(
                {
                    "secretThing": "do-not-print",
                    "mcpServers": {"kanban": {"command": "agent-kanban", "args": ["mcp"]}},
                },
                f,
            )
        r = doctor.check_mcp_registration(home_dir=home, extra_dirs=[])
        self.assertEqual(r["status"], "ok")
        self.assertNotIn("secretThing", r["message"])

    def test_d05_new_registration_ok(self):
        home = os.path.join(self._tmpdir, "home3")
        os.makedirs(home)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"kanban": {"command": "agent-kanban", "args": ["mcp"]}}}, f)
        r = doctor.check_mcp_registration(home_dir=home, extra_dirs=[])
        self.assertEqual(r["status"], "ok")

    def test_d05_malformed_shapes_warn_not_crash(self):
        # Valid JSON but wrong shapes must not crash the check — they are
        # treated as "not registered" (warn).
        shapes = [
            ["not", "a", "dict"],  # top-level list
            {"mcpServers": ["a", "b"]},  # mcpServers is a list
            {"mcpServers": {"kanban": "agent-kanban mcp"}},  # entry is a string
        ]
        for i, shape in enumerate(shapes):
            home = os.path.join(self._tmpdir, f"bad{i}")
            os.makedirs(home)
            with open(os.path.join(home, ".claude.json"), "w") as f:
                json.dump(shape, f)
            r = doctor.check_mcp_registration(home_dir=home, extra_dirs=[])
            self.assertEqual(r["status"], "warn", f"shape {i}: {r}")
            self.assertIn("not registered", r["message"])

    def test_d05_malformed_config_does_not_kill_doctor(self):
        home = os.path.join(self._tmpdir, "badmain")
        os.makedirs(home)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"kanban": "oops"}}, f)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = doctor.main(
                json_out=True,
                runner=FakeRunner(),
                http=fake_http(error=OSError("down")),
                home_dir=home,
                extra_dirs=[],
            )
        out = {r["id"]: r for r in json.loads(buf.getvalue())}
        self.assertEqual(out["D05"]["status"], "warn")
        self.assertIn(rc, (0, 1))

    def test_d05_project_scoped_registration(self):
        cfg = {
            "mcpServers": {},
            "projects": {
                "/w/acme": {"mcpServers": {"kanban": {"command": "agent-kanban", "args": ["mcp"]}}},
                "/w/other": {"mcpServers": {"kanban": {"command": "/u/.local/bin/agent-kanban", "args": ["mcp"]}}},
                "/w/none": {"secretThing": "do-not-print"},
            },
        }
        with open(os.path.join(self._tmpdir, ".claude.json"), "w") as f:
            json.dump(cfg, f)
        r = doctor.check_mcp_registration(home_dir=self._tmpdir, extra_dirs=[])
        self.assertEqual(r["status"], "ok")
        self.assertIn("2 config(s)", r["message"])
        self.assertNotIn("do-not-print", r["message"])

    def test_d03_compares_db_with_describe(self):
        # check_server compares /api/health `db` against db.describe() unless `database` is given.
        r = doctor.check_server(18765, http=fake_http({"version": __version__, "db": _db.describe()}))
        self.assertEqual(r["status"], "ok", r["message"])
        other = "postgresql://elsewhere:5432/other"
        r = doctor.check_server(18765, http=fake_http({"version": __version__, "db": other}))
        self.assertEqual(r["status"], "warn")
        self.assertIn("db", r["message"])
        r = doctor.check_server(18765, http=fake_http({"version": __version__, "db": other}), database=other)
        self.assertEqual(r["status"], "ok", r["message"])

    def test_d06_stuck_paused_warns(self):
        k.list_tasks()
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO tasks(title,status,paused_until,created_at,updated_at) VALUES ('stuck','paused',NULL,%s,%s)",
                (time.time(), time.time()),
            )
        r = doctor.check_stuck()
        self.assertEqual(r["status"], "warn")
        self.assertIn("#1", r["message"])

    def test_d06_clean_ok(self):
        k.list_tasks()
        r = doctor.check_stuck()
        self.assertEqual(r["status"], "ok")

    def _empty_schema(self):
        """Point KANBAN_DATABASE_URL at a brand-new schema with no tables (nothing has opened a pool on it)."""
        name, url = create_schema()
        os.environ["KANBAN_DATABASE_URL"] = url
        _db.close_pool()
        self.addCleanup(drop_schema, name)
        self.addCleanup(_db.close_pool)

    def test_d06_empty_schema_no_error(self):
        self._empty_schema()
        r = doctor.check_stuck()
        self.assertNotEqual(r["status"], "error", r["message"])

    def test_doctor_is_read_only_and_points_at_migrate(self):
        self._empty_schema()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = doctor.main(
                json_out=True,
                runner=FakeRunner(),
                http=fake_http(error=OSError("down")),
                home_dir=self._tmpdir,
                extra_dirs=[],
            )
        out = {r["id"]: r for r in json.loads(buf.getvalue())}
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["D02"]["status"], "warn")
        self.assertIn("agent-kanban migrate", out["D02"]["message"])
        self.assertEqual(out["D06"]["status"], "warn")  # skipped: database not ready
        self.assertEqual(out["D08"]["status"], "warn")
        c = doctor._connect()
        try:
            self.assertEqual(_db.schema_version(c), 0, "doctor must not migrate")
        finally:
            c.close()

    def test_d02_no_url_configured_is_error(self):
        os.environ.pop("KANBAN_DATABASE_URL")
        r = doctor.check_db()
        self.assertEqual(r["status"], "error")
        self.assertIn("KANBAN_DATABASE_URL", r["message"])

    def test_exit_code(self):
        results = [{"id": "D01", "status": "ok", "message": "x"}, {"id": "D02", "status": "error", "message": "y"}]
        self.assertEqual(doctor._exit_code(results), 1)
        results[1]["status"] = "warn"
        self.assertEqual(doctor._exit_code(results), 0)

    def test_json_output(self):
        k.list_tasks()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = doctor.main(
                json_out=True,
                runner=FakeRunner(),
                http=fake_http(error=OSError("down")),
                home_dir=self._tmpdir,
                extra_dirs=[],
            )
        out = json.loads(buf.getvalue())
        self.assertIsInstance(out, list)
        self.assertEqual({r["id"] for r in out}, {"D01", "D02", "D03", "D04", "D05", "D06", "D08", "D09"})
        self.assertEqual(rc, 0)


class TestDoctorCrypto(unittest.TestCase):
    """D09: AES-GCM key ring check — never prints key material."""

    def setUp(self):
        self._old = os.environ.get("KANBAN_ENCRYPTION_KEYS")
        os.environ.pop("KANBAN_ENCRYPTION_KEYS", None)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("KANBAN_ENCRYPTION_KEYS", None)
        else:
            os.environ["KANBAN_ENCRYPTION_KEYS"] = self._old

    def test_d09_unset_warns_jira_off(self):
        r = doctor.check_crypto()
        self.assertEqual(r["id"], "D09")
        self.assertEqual(r["status"], "warn")
        self.assertIn("KANBAN_ENCRYPTION_KEYS", r["message"])

    def test_d09_malformed_is_error_without_key_material(self):
        os.environ["KANBAN_ENCRYPTION_KEYS"] = f"k1:{D09_K1},K2:{D09_K1}"
        r = doctor.check_crypto()
        self.assertEqual(r["status"], "error")
        self.assertNotIn(D09_K1, r["message"])

    def test_d09_valid_ring_ok(self):
        os.environ["KANBAN_ENCRYPTION_KEYS"] = f"k1:{D09_K1}"
        r = doctor.check_crypto()
        try:
            from agent_kanban.auth import secretbox

            secretbox._aesgcm()
        except secretbox.SecretboxError:
            self.assertEqual(r["status"], "error")
            self.assertIn("cryptography", r["message"])
        else:
            self.assertEqual(r["status"], "ok", r["message"])
            self.assertNotIn(D09_K1, r["message"])


if __name__ == "__main__":
    unittest.main()

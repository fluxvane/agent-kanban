"""launchd service install/uninstall/status — FakeRunner only, never real launchctl."""

import os
import plistlib
import unittest
import unittest.mock

from agent_kanban import config
from agent_kanban.client import service
from tests.helpers import TempDBTestCase


class FakeRunner:
    """Records calls; never touches the system."""

    def __init__(self, bootout_rc=0):
        self.calls = []
        self.files = {}
        self.bootout_rc = bootout_rc

    def run(self, cmd):
        self.calls.append(("run", list(cmd)))
        if cmd[:2] == ["launchctl", "print"]:
            return 1, "", ""
        if cmd[:2] == ["launchctl", "bootout"]:
            return self.bootout_rc, "", "bootout failed" if self.bootout_rc else ""
        return 0, "", ""

    def makedirs(self, path, mode=0o777, exist_ok=False):
        self.calls.append(("makedirs", str(path), oct(mode), exist_ok))

    def write_file(self, path, data):
        self.calls.append(("write_file", str(path)))
        self.files[str(path)] = data

    def remove(self, path):
        self.calls.append(("remove", str(path)))


def _free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestService(TempDBTestCase):
    def setUp(self):
        super().setUp()
        # These tests exercise the launchd path; pretend to be macOS so they
        # also run on Linux CI (platform-specific tests patch this back).
        patcher = unittest.mock.patch.object(service.sys, "platform", "darwin")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch.dict(os.environ, {"KANBAN_LEASE_SECS": "77"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dry_run_prints_plist_no_calls(self):
        r = FakeRunner()
        port = _free_port()
        out = []
        rc = service.install(port=port, dry_run=True, runner=r, out=out.append)
        self.assertEqual(rc, 0)
        self.assertEqual(r.calls, [])
        text = "\n".join(out)
        self.assertIn(service.LABEL, text)
        self.assertIn(str(port), text)
        self.assertIn("KANBAN_LEASE_SECS", text)
        self.assertNotIn(self.dbpath, text)  # the DB URL is never written to the plist
        self.assertIn("bootstrap", text)

    def test_install_writes_plist_and_bootstraps(self):
        r = FakeRunner()
        port = _free_port()
        out = []
        rc = service.install(port=port, runner=r, out=out.append)
        self.assertEqual(rc, 0, "\n".join(out))
        kinds = [c[0] for c in r.calls]
        self.assertEqual(kinds, ["makedirs", "write_file", "run"])
        write = [c for c in r.calls if c[0] == "write_file"][0]
        self.assertTrue(write[1].endswith(f"{service.LABEL}.plist"))
        plist = plistlib.loads(r.files[write[1]])
        self.assertEqual(plist["Label"], service.LABEL)
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(plist["KeepAlive"])
        env = plist["EnvironmentVariables"]
        self.assertEqual(env["KANBAN_LEASE_SECS"], "77")
        self.assertEqual(env["KANBAN_HOME"], os.environ["KANBAN_HOME"])
        self.assertNotIn("KANBAN_DATABASE_URL", env)  # the URL must not land in a world-readable plist
        self.assertNotIn(self.dbpath, r.files[write[1]].decode())
        boot = r.calls[-1][1]
        self.assertEqual(boot[:2], ["launchctl", "bootstrap"])
        self.assertIn(write[1], boot)

    def test_install_passes_host_and_allow_host_to_plist(self):
        r = FakeRunner()
        port = _free_port()
        out = []
        rc = service.install(port=port, host="0.0.0.0", allow_hosts=["kanban.example.test"], runner=r, out=out.append)
        self.assertEqual(rc, 0, "\n".join(out))
        write = [c for c in r.calls if c[0] == "write_file"][0]
        plist = plistlib.loads(r.files[write[1]])
        args = plist["ProgramArguments"]
        self.assertIn("--host", args)
        self.assertEqual(args[args.index("--host") + 1], "0.0.0.0")
        self.assertIn("--allow-host", args)
        self.assertEqual(args[args.index("--allow-host") + 1], "kanban.example.test")

    def test_install_makedirs_goes_through_runner(self):
        # All system effects must go through Runner — no direct os.makedirs.
        r = FakeRunner()
        out = []
        rc = service.install(port=_free_port(), runner=r, out=out.append)
        self.assertEqual(rc, 0, "\n".join(out))
        kinds = [c[0] for c in r.calls]
        self.assertEqual(kinds, ["makedirs", "write_file", "run"])
        mk = [c for c in r.calls if c[0] == "makedirs"][0]
        self.assertEqual(mk[1], config.home())
        self.assertEqual(mk[2], "0o700")
        self.assertTrue(mk[3])

    def test_install_port_zero_not_defaulted(self):
        # --port 0 is an explicit value, not "unset" — must not become 8765.
        r = FakeRunner()
        out = []
        rc = service.install(port=0, dry_run=True, runner=r, out=out.append)
        self.assertEqual(rc, 0)
        text = "\n".join(out)
        self.assertIn("<string>0</string>", text)
        self.assertNotIn("<string>8765</string>", text)

    def test_uninstall_unsupported_platform(self):
        r = FakeRunner()
        out = []
        with unittest.mock.patch.object(service.sys, "platform", "win32"):
            rc = service.uninstall(runner=r, out=out.append)
        self.assertEqual(rc, 2)
        self.assertEqual(r.calls, [])
        self.assertIn("not supported", "\n".join(out))

    def test_uninstall_bootout_failure_keeps_plist(self):
        r = FakeRunner(bootout_rc=1)
        out = []
        rc = service.uninstall(runner=r, out=out.append)
        self.assertEqual(rc, 1)
        self.assertIn("bootout", "\n".join(out))
        kinds = [c[0] for c in r.calls]
        self.assertEqual(kinds, ["run"])  # plist NOT removed on failure

    def test_install_rejects_ipv6_host_cleanly(self):
        # AF_INET-only binding: an IPv6 --host must give a clear error, not a
        # crash or a misleading "port in use" from the free-port probe.
        r = FakeRunner()
        out = []
        rc = service.install(port=_free_port(), host="::1", runner=r, out=out.append)
        self.assertEqual(rc, 1)
        self.assertIn("IPv6", "\n".join(out))
        self.assertEqual(r.calls, [])

    def test_port_in_use_blocks_install(self):
        import socket

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        try:
            r = FakeRunner()
            out = []
            rc = service.install(port=port, runner=r, out=out.append)
            self.assertEqual(rc, 1)
            self.assertIn("in use", "\n".join(out))
        finally:
            s.close()

    def test_uninstall_bootout_then_remove(self):
        r = FakeRunner()
        out = []
        rc = service.uninstall(runner=r, out=out.append)
        self.assertEqual(rc, 0)
        kinds = [c[0] for c in r.calls]
        self.assertEqual(kinds, ["run", "remove"])
        self.assertEqual(r.calls[0][1][:2], ["launchctl", "bootout"])
        self.assertIn(service.LABEL, r.calls[0][1][2])
        self.assertTrue(r.calls[1][1].endswith(f"{service.LABEL}.plist"))

    def test_uninstall_dry_run(self):
        r = FakeRunner()
        out = []
        rc = service.uninstall(dry_run=True, runner=r, out=out.append)
        self.assertEqual(rc, 0)
        self.assertEqual(r.calls, [])
        self.assertIn("bootout", "\n".join(out))


class FakeSystemdRunner(FakeRunner):
    """FakeRunner that also answers systemctl --user calls."""

    def __init__(self, active=True, pid="4242", fail_enable=False):
        super().__init__()
        self.active = active
        self.pid = pid
        self.fail_enable = fail_enable

    def run(self, cmd):
        self.calls.append(("run", list(cmd)))
        if cmd[:2] == ["systemctl", "--user"]:
            sub = cmd[2]
            if sub == "is-active":
                return (0, "active\n", "") if self.active else (3, "inactive\n", "")
            if sub == "show":
                return 0, f"{self.pid}\n", ""
            if sub == "enable" and self.fail_enable:
                return 1, "", "enable failed"
            return 0, "", ""
        return super().run(cmd)


class TestServiceSystemd(TempDBTestCase):
    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.object(service.sys, "platform", "linux")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_install_writes_unit_and_enables(self):
        r = FakeSystemdRunner()
        out = []
        rc = service.install(port=_free_port(), runner=r, out=out.append)
        self.assertEqual(rc, 0)
        write = next(c for c in r.calls if c[0] == "write_file")
        self.assertTrue(write[1].endswith(service.UNIT))
        unit = r.files[write[1]].decode()
        self.assertIn("ExecStart=", unit)
        self.assertIn("WantedBy=default.target", unit)
        cmds = [" ".join(c[1]) for c in r.calls if c[0] == "run"]
        self.assertTrue(any("daemon-reload" in c for c in cmds))
        self.assertTrue(any(f"enable --now {service.UNIT}" in c for c in cmds))

    def test_install_passes_host_and_allow_host_to_unit(self):
        r = FakeSystemdRunner()
        port = _free_port()
        out = []
        rc = service.install(port=port, host="0.0.0.0", allow_hosts=["kanban.example.test"], runner=r, out=out.append)
        self.assertEqual(rc, 0, "\n".join(out))
        write = next(c for c in r.calls if c[0] == "write_file")
        unit = r.files[write[1]].decode()
        exec_line = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        self.assertIn("--host 0.0.0.0", exec_line)
        self.assertIn("--allow-host kanban.example.test", exec_line)

    def test_install_dry_run_no_calls(self):
        r = FakeSystemdRunner()
        out = []
        rc = service.install(port=_free_port(), dry_run=True, runner=r, out=out.append)
        self.assertEqual(rc, 0)
        self.assertEqual(r.calls, [])
        text = "\n".join(out)
        self.assertIn("[Service]", text)
        self.assertIn("enable", text)

    def test_install_enable_failure_returns_1(self):
        r = FakeSystemdRunner(fail_enable=True)
        out = []
        rc = service.install(port=_free_port(), runner=r, out=out.append)
        self.assertEqual(rc, 1)
        self.assertIn("failed", "\n".join(out))

    def test_uninstall_disables_and_removes_unit(self):
        r = FakeSystemdRunner()
        out = []
        rc = service.uninstall(runner=r, out=out.append)
        self.assertEqual(rc, 0)
        cmds = [" ".join(c[1]) for c in r.calls if c[0] == "run"]
        self.assertTrue(any(f"disable --now {service.UNIT}" in c for c in cmds))
        removed = [c for c in r.calls if c[0] == "remove"]
        self.assertTrue(removed[0][1].endswith(service.UNIT))

    def test_status_reports_active_pid(self):
        r = FakeSystemdRunner(active=True, pid="777")
        out = []
        service.status(runner=r, out=out.append)
        text = "\n".join(out)
        self.assertIn("state=active", text)
        self.assertIn("pid=777", text)

    def test_status_inactive(self):
        r = FakeSystemdRunner(active=False)
        out = []
        service.status(runner=r, out=out.append)
        self.assertIn("inactive", "\n".join(out))


if __name__ == "__main__":
    unittest.main()

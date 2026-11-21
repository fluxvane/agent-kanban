"""Service management for the agent-kanban web board.

macOS: launchd agent (~/Library/LaunchAgents). Linux: systemd --user unit
(~/.config/systemd/user). Every system interaction goes through a Runner so
tests can use a FakeRunner — this module never calls launchctl/systemctl
directly at import or in tests.
"""

import os
import plistlib
import shutil
import socket
import subprocess
import sys
import urllib.request

from agent_kanban import config

LABEL = "io.github.fluxvane.agent-kanban"
UNIT = "agent-kanban.service"
# KANBAN_DATABASE_URL is deliberately not passed through: it carries the database password and
# a unit file/plist is world-readable plain text. The service reads `[storage] database_url`
# from <KANBAN_HOME>/config.toml (chmod 600) instead.
ENV_PASSTHROUGH = ("KANBAN_HOME", "KANBAN_LEASE_SECS", "KANBAN_DB_POOL_MAX")


class Runner:
    """Real system calls: subprocess, file write, file remove."""

    def run(self, cmd):
        r = subprocess.run(cmd, capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr

    def makedirs(self, path, mode=0o777, exist_ok=False):
        os.makedirs(path, mode=mode, exist_ok=exist_ok)

    def write_file(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def remove(self, path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _uid():
    return os.getuid()


def _plist_path():
    return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


def _unit_path():
    return os.path.expanduser(f"~/.config/systemd/user/{UNIT}")


def _systemctl(runner, *args):
    """`systemctl --user …`; returns (127, '', msg) when systemctl is absent."""
    try:
        return runner.run(["systemctl", "--user", *args])
    except FileNotFoundError:
        return 127, "", "systemctl not found"


def _serve_args(port, host, allow_hosts):
    args = ["serve", "--port", str(port)]
    if host:
        args += ["--host", host]
    for h in allow_hosts or ():
        args += ["--allow-host", h]
    return args


def _build_unit(port, host=None, allow_hosts=None):
    exe = shutil.which("agent-kanban")
    args = [exe] if exe else [sys.executable, "-m", "agent_kanban"]
    args += _serve_args(port, host, allow_hosts)
    env = "".join(f'Environment="{k}={os.environ[k]}"\n' for k in ENV_PASSTHROUGH if os.environ.get(k))
    return (
        "[Unit]\n"
        "Description=agent-kanban web board\n"
        "After=default.target\n"
        "\n"
        "[Service]\n"
        f"ExecStart={' '.join(args)}\n"
        f"{env}"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _port_free(port, host=None):
    """Probe whether `port` is free on `host` (default/None -> 127.0.0.1, same
    as an unset `serve --host`). "0.0.0.0" binds INADDR_ANY, same as ""."""
    host = host or "127.0.0.1"
    s = socket.socket()
    try:
        s.bind(("" if host == "0.0.0.0" else host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _build_plist(port, host=None, allow_hosts=None):
    exe = shutil.which("agent-kanban")
    args = [exe] if exe else [sys.executable, "-m", "agent_kanban"]
    args += _serve_args(port, host, allow_hosts)
    home = config.home()
    env = {k: os.environ[k] for k in ENV_PASSTHROUGH if os.environ.get(k)}
    return {
        "Label": LABEL,
        "ProgramArguments": args,
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "StandardOutPath": os.path.join(home, "web.log"),
        "StandardErrorPath": os.path.join(home, "web.log"),
    }


def install(port=None, host=None, allow_hosts=None, force=False, dry_run=False, runner=None, out=print):
    """Install the service. Returns an exit code (0 ok, 1 error, 2 unsupported OS)."""
    if host and ":" in host:
        # Same AF_INET-only limitation as server.app.make_server(): binding an
        # IPv6 literal isn't supported, and _port_free()'s socket probe would
        # otherwise misreport this as "port in use" instead of the real error.
        out(f"--host {host!r}: IPv6 bind addresses are not supported; use an IPv4 address or hostname")
        return 1
    runner = runner or Runner()
    if sys.platform == "darwin":
        return _install_launchd(port, host, allow_hosts, force, dry_run, runner, out)
    if sys.platform.startswith("linux"):
        return _install_systemd(port, host, allow_hosts, force, dry_run, runner, out)
    out("not supported on this OS")
    return 2


def _install_systemd(port, host, allow_hosts, force, dry_run, runner, out):
    port = port if port is not None else config.setting("server", "port", 8765, env="KANBAN_PORT")
    unit_path = _unit_path()
    unit = _build_unit(port, host, allow_hosts)
    cmds = [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", UNIT],
    ]

    if dry_run:
        out(unit)
        for c in cmds:
            out("would run: " + " ".join(c))
        return 0

    rc, _, e = _systemctl(runner, "daemon-reload")
    if rc == 127:
        out(f"systemd not available: {e}")
        return 2
    if not _port_free(port, host) and not force:
        out(f"port {port} is in use")
        return 1

    runner.makedirs(config.home(), mode=0o700, exist_ok=True)
    runner.write_file(unit_path, unit.encode())
    for c in cmds[1:]:
        rc, o, e = _systemctl(runner, *c[2:])
        if rc != 0:
            out(f"{' '.join(c)} failed: {e or o}")
            return 1
    out(f"installed {UNIT} on port {port}")
    return 0


def _install_launchd(port, host, allow_hosts, force, dry_run, runner, out):
    port = port if port is not None else config.setting("server", "port", 8765, env="KANBAN_PORT")
    plist_path = _plist_path()
    plist = _build_plist(port, host, allow_hosts)
    boot = ["launchctl", "bootstrap", f"gui/{_uid()}", plist_path]

    if dry_run:
        out(plistlib.dumps(plist).decode())
        out("would run: " + " ".join(boot))
        return 0

    if not _port_free(port, host) and not force:
        out(f"port {port} is in use")
        return 1

    runner.makedirs(config.home(), mode=0o700, exist_ok=True)
    runner.write_file(plist_path, plistlib.dumps(plist))
    rc, o, e = runner.run(boot)
    if rc != 0:
        out(f"launchctl bootstrap failed: {e or o}")
        return 1
    out(f"installed {LABEL} on port {port}")
    return 0


def uninstall(dry_run=False, runner=None, out=print):
    runner = runner or Runner()
    if sys.platform == "darwin":
        return _uninstall_launchd(dry_run, runner, out)
    if sys.platform.startswith("linux"):
        return _uninstall_systemd(dry_run, runner, out)
    out("not supported on this OS")
    return 2


def _uninstall_systemd(dry_run, runner, out):
    unit_path = _unit_path()
    cmds = [
        ["systemctl", "--user", "disable", "--now", UNIT],
        ["systemctl", "--user", "daemon-reload"],
    ]
    if dry_run:
        for c in cmds:
            out("would run: " + " ".join(c))
        out(f"would remove: {unit_path}")
        return 0
    rc, o, e = _systemctl(runner, "disable", "--now", UNIT)
    if rc == 127:
        out(f"systemd not available: {e}")
        return 2
    if rc != 0:
        out(f"systemctl disable failed: {e or o or f'rc={rc}'}")
        return 1
    runner.remove(unit_path)
    _systemctl(runner, "daemon-reload")
    out(f"uninstalled {UNIT}")
    return 0


def _uninstall_launchd(dry_run, runner, out):
    plist_path = _plist_path()
    cmd = ["launchctl", "bootout", f"gui/{_uid()}/{LABEL}"]
    if dry_run:
        out("would run: " + " ".join(cmd))
        out(f"would remove: {plist_path}")
        return 0
    rc, o, e = runner.run(cmd)
    if rc != 0:
        out(f"launchctl bootout failed: {e or o or f'rc={rc}'}")
        return 1
    runner.remove(plist_path)
    out(f"uninstalled {LABEL}")
    return 0


def status(runner=None, out=print):
    """Summarize service state + GET /api/health."""
    runner = runner or Runner()
    port = config.setting("server", "port", 8765, env="KANBAN_PORT")
    if sys.platform == "darwin":
        _status_launchd(runner, out)
    elif sys.platform.startswith("linux"):
        _status_systemd(runner, out)
    else:
        out("service: not supported on this OS")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
            import json

            h = json.loads(r.read())
        out(f"health: ok version={h.get('version')} db={h.get('db')} pid={h.get('pid')}")
    except Exception as e:
        out(f"health: not reachable on 127.0.0.1:{port} ({e})")
    return 0


def _status_systemd(runner, out):
    rc, o, e = _systemctl(runner, "is-active", UNIT)
    if rc == 127:
        out(f"{UNIT}: systemd not available ({e})")
        return
    state = o.strip() or "unknown"
    if rc != 0:
        out(f"{UNIT}: {state}")
        return
    _, o2, _ = _systemctl(runner, "show", UNIT, "--property=MainPID", "--value")
    out(f"{UNIT}: state={state} pid={o2.strip() or '?'}")


def _status_launchd(runner, out):
    rc, o, _ = runner.run(["launchctl", "print", f"gui/{_uid()}/{LABEL}"])
    if rc != 0:
        out(f"{LABEL}: not loaded")
    else:
        state = pid = None
        for line in o.splitlines():
            ls = line.strip()
            if ls.startswith("state ="):
                state = ls.split("=", 1)[1].strip()
            elif ls.startswith("pid ="):
                pid = ls.split("=", 1)[1].strip()
        out(f"{LABEL}: state={state or '?'} pid={pid or '?'}")


def main(a, runner=None):
    """CLI entry: `a` is the parsed args namespace for `service <cmd>`."""
    if a.service_cmd == "install":
        return install(
            port=a.port,
            host=getattr(a, "host", None),
            allow_hosts=getattr(a, "allow_host", None),
            force=a.force,
            dry_run=a.dry_run,
            runner=runner,
        )
    if a.service_cmd == "uninstall":
        return uninstall(dry_run=a.dry_run, runner=runner)
    if a.service_cmd == "status":
        return status(runner=runner)
    return 2

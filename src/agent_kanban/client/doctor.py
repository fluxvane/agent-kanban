"""`agent-kanban doctor` — health checks D01-D09.

Every check is a separate function returning {id, status, message} with
injected dependencies (runner, http, home_dir) so tests never touch the real
system. Exit code is 1 if any check is an error, else 0.
"""

import json
import os
import sys
import time
import urllib.request

from agent_kanban import __version__, config
from agent_kanban.client import service
from agent_kanban.core.transitions import PRIVILEGED, role_of
from agent_kanban.storage import db as _db


def _result(id_, status, message):
    return {"id": id_, "status": status, "message": message}


def check_python():
    v = sys.version_info
    if v >= (3, 11):
        return _result("D01", "ok", f"python {v.major}.{v.minor}.{v.micro}")
    return _result("D01", "error", f"python {v.major}.{v.minor} < 3.11 required")


def _connect():
    """A short-lived read-only autocommit connection straight to the configured database:
    doctor never goes through the pool (which would create or migrate the schema)."""
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(_db.url(), autocommit=True, row_factory=dict_row, connect_timeout=5)


def check_db():
    """D02: the database answers, has the agent-kanban schema at the latest version, and the
    pool settings fit under the server's connection limit."""
    try:
        url = _db.url()
    except _db.DatabaseConfigError as e:
        return _result("D02", "error", str(e))
    where = _db.describe(url)
    try:
        c = _connect()
    except ImportError:
        return _result("D02", "error", "psycopg is not installed: pip install 'agent-kanban[server]'")
    except Exception as e:
        return _result("D02", "error", f"{where}: cannot connect: {str(e).strip().splitlines()[0] if str(e) else e}")
    try:
        version = _db.schema_version(c)
        limit = int(c.execute("SELECT current_setting('max_connections') AS n").fetchone()["n"])
    except Exception as e:
        return _result("D02", "error", f"{where}: {e}")
    finally:
        c.close()
    pool_min, pool_max = _db._pool_size()
    if version == 0:
        return _result(
            "D02", "warn", f"{where}: no schema yet; it is created on first use (or run `agent-kanban migrate`)"
        )
    if version < _db.LATEST_SCHEMA:
        return _result(
            "D02",
            "warn",
            f"{where}: schema_version={version} < {_db.LATEST_SCHEMA}; run `agent-kanban migrate` "
            "(it also migrates on the next open)",
        )
    if pool_max > limit * 0.9:
        return _result(
            "D02",
            "warn",
            f"{where}: schema_version={version}, but pool max {pool_max} is close to the server's "
            f"max_connections={limit}; lower KANBAN_DB_POOL_MAX",
        )
    return _result("D02", "ok", f"{where}: ok, schema_version={version}, pool {pool_min}-{pool_max}")


def _http_get(url, timeout=2):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def check_server(port, http=None, database=None):
    http = http or _http_get
    try:
        h = http(f"http://127.0.0.1:{port}/api/health")
    except Exception as e:
        return _result("D03", "warn", f"server not reachable on 127.0.0.1:{port} ({e})")
    problems = []
    if h.get("version") != __version__:
        problems.append(f"version {h.get('version')} != {__version__}")
    expected = database or _db.describe()
    if (h.get("db") or "") != expected:
        problems.append(f"db {h.get('db')} != {expected}")
    if problems:
        return _result("D03", "warn", "server running but differs: " + "; ".join(problems))
    return _result("D03", "ok", f"server up on 127.0.0.1:{port} (v{h.get('version')})")


def check_launchd(runner):
    rc, o_new, _ = runner.run(["launchctl", "print", f"gui/{os.getuid()}/{service.LABEL}"])
    if rc == 0:
        state = pid = "?"
        for line in o_new.splitlines():
            ls = line.strip()
            if ls.startswith("state ="):
                state = ls.split("=", 1)[1].strip()
            elif ls.startswith("pid ="):
                pid = ls.split("=", 1)[1].strip()
        return _result("D04", "ok", f"{service.LABEL}: state={state} pid={pid}")
    return _result("D04", "warn", f"{service.LABEL} not loaded (service install to enable)")


def check_systemd(runner):
    try:
        rc, o, e = runner.run(["systemctl", "--user", "is-active", service.UNIT])
    except FileNotFoundError:
        return _result("D04", "warn", "systemctl not found (service install unsupported here)")
    state = o.strip() or "unknown"
    if rc != 0:
        return _result("D04", "warn", f"{service.UNIT}: {state} (service install to enable)")
    try:
        _, o2, _ = runner.run(["systemctl", "--user", "show", service.UNIT, "--property=MainPID", "--value"])
    except FileNotFoundError:
        o2 = ""
    return _result("D04", "ok", f"{service.UNIT}: state={state} pid={o2.strip() or '?'}")


def check_service(runner):
    if sys.platform == "darwin":
        return check_launchd(runner)
    if sys.platform.startswith("linux"):
        return check_systemd(runner)
    return _result("D04", "warn", f"service checks unsupported on {sys.platform}")


def check_mcp_registration(home_dir=None, extra_dirs=None):
    """Read .claude.json files; extract ONLY mcpServers.kanban — nothing else
    from those files is ever read into output."""
    home_dir = home_dir or os.path.expanduser("~")
    candidates = [os.path.join(home_dir, ".claude.json")]
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg_dir:
        candidates.append(os.path.join(cfg_dir, ".claude.json"))
    for d in extra_dirs or []:
        candidates.append(os.path.join(d, ".claude.json"))

    found = []
    for p in candidates:
        try:
            with open(p) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        # user scope: top-level mcpServers; local scope: projects[<path>].mcpServers
        scopes = [(p, data.get("mcpServers"))]
        projects = data.get("projects")
        if isinstance(projects, dict):
            for proj, pdata in projects.items():
                if isinstance(pdata, dict):
                    scopes.append((f"{p} (project {proj})", pdata.get("mcpServers")))
        for where, servers in scopes:
            if not isinstance(servers, dict):
                continue
            entry = servers.get("kanban")
            if not isinstance(entry, dict):
                continue
            found.append(where)
    if found:
        return _result("D05", "ok", f"kanban MCP registered in {len(found)} config(s)")
    return _result("D05", "warn", "kanban MCP not registered in any .claude.json")


def check_stuck():
    """D06: tasks in a state nothing will ever move them out of."""
    try:
        c = _connect()
    except _db.DatabaseConfigError as e:
        return _result("D06", "warn", f"skipped: {e}")
    except Exception as e:
        return _result(
            "D06", "warn", f"skipped: database unreachable ({str(e).strip().splitlines()[0] if str(e) else e})"
        )
    try:
        if _db.schema_version(c) == 0:
            return _result("D06", "ok", "no tasks table yet")
        stuck = [r["id"] for r in c.execute("SELECT id FROM tasks WHERE status='paused' AND paused_until IS NULL")]
        for r in c.execute(
            "SELECT id, assignee FROM tasks WHERE status IN ('claimed','in_progress','waiting_ci') "
            "AND lease_expires_at IS NULL"
        ):
            if r["assignee"] and role_of(r["assignee"]) not in PRIVILEGED:
                stuck.append(r["id"])
        stale_secs = config.setting("defaults", "stale_secs", 900, env="KANBAN_STALE_SECS")
        cutoff = time.time() - stale_secs
        for r in c.execute(
            "SELECT t.id FROM tasks t WHERE t.assignee != '' "
            "AND t.status IN ('todo','claimed','in_progress','waiting_ci','review','blocked','paused') "
            "AND COALESCE((SELECT MAX(p.last_seen) FROM presence p WHERE p.name = t.assignee), 0) < %s",
            (cutoff,),
        ):
            stuck.append(r["id"])
    except Exception as e:
        return _result("D06", "error", f"{_db.describe()}: {e}")
    finally:
        c.close()
    if stuck:
        return _result("D06", "warn", "stuck tasks: " + ", ".join(f"#{i}" for i in sorted(set(stuck))))
    return _result("D06", "ok", "no stuck tasks")


def check_mr_sync():
    """D09: is MR state actually being synced? Without a GitLab token every linked MR stays blank."""
    from agent_kanban.integrations import gitlab

    tok = gitlab.token()
    try:
        c = _connect()
        row = c.execute(
            "SELECT COUNT(*) AS links, COUNT(*) FILTER (WHERE ms.checked_at IS NOT NULL) AS synced"
            " FROM tasks CROSS JOIN LATERAL jsonb_array_elements(tasks.links::jsonb) lk"
            " LEFT JOIN mr_state ms ON ms.task_id=tasks.id AND ms.ref=lk->>'ref'"
            " WHERE lk->>'kind'='mr'"
        ).fetchone()
    except Exception as e:
        return _result("D09", "warn", f"MR sync check failed: {e}")
    finally:
        c.close()
    links, synced = row["links"], row["synced"]
    if not tok:
        return _result(
            "D09",
            "warn",
            f"GitLab token: missing (set KANBAN_GITLAB_TOKEN on the server; mr-sync cannot run); {synced}/{links} MR links synced",
        )
    if links and not synced:
        return _result(
            "D09", "warn", f"GitLab token: found; 0/{links} MR links synced yet (run `agent-kanban mr-sync`)"
        )
    return _result("D09", "ok", f"GitLab token: found; {synced}/{links} MR links synced")


def check_retention():
    """D08: what `gc` would remove, and how big the app's tables are."""
    from agent_kanban.storage import gc

    try:
        p = gc.plan()
    except Exception as e:
        return _result("D08", "warn", f"retention check failed: {e}")
    size_mb = p["db_bytes"] / 1_048_576
    pending = {k: v for k, v in p["counts"].items() if v}
    if pending:
        detail = ", ".join(f"{k}={v}" for k, v in pending.items())
        return _result("D08", "warn", f"data {size_mb:.1f} MB; gc would remove {detail} (run `agent-kanban gc`)")
    return _result("D08", "ok", f"data {size_mb:.1f} MB; nothing to clean up")


def _exit_code(results):
    return 1 if any(r["status"] == "error" for r in results) else 0


def main(json_out=False, runner=None, http=None, home_dir=None, extra_dirs=None):
    from agent_kanban.client.service import Runner

    runner = runner or Runner()
    port = config.setting("server", "port", 8765, env="KANBAN_PORT")
    db_check = check_db()
    ready = db_check["status"] == "ok"  # never create or migrate a schema just to look at it
    skipped = lambda id_: _result(id_, "warn", "skipped: database not ready (see D02)")  # noqa: E731
    results = [
        check_python(),
        db_check,
        check_server(port, http=http),
        check_service(runner),
        check_mcp_registration(home_dir=home_dir, extra_dirs=extra_dirs),
        check_stuck() if ready else skipped("D06"),
        check_retention() if ready else skipped("D08"),
        check_mr_sync() if ready else skipped("D09"),
    ]
    if json_out:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            print(f"{r['id']} {r['status']:<5} {r['message']}")
    return _exit_code(results)

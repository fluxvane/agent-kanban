#!/usr/bin/env python3
"""Kanban CLI (same functions as the MCP server). Examples:
  agent-kanban list [--lane worker|standin|owner] [--all] [--board NAME|*] [--json [--full] [--format table]]
  agent-kanban add "title" --desc "..." --lane worker --repo be-app --prio 1
  agent-kanban claim W97 [--id 12] [--lane worker] [--lease 1800]
  agent-kanban update 12 W97 --status in_progress --note "building"
  agent-kanban update 12 W97 --mr be-app!1492
  agent-kanban move 12 MAIN --lane standin   # or: update 12 MAIN --lane standin (orchestrator/owner only)
  agent-kanban done 12 W97 --report "MR !1492 green"
  agent-kanban block 12 W97 --note "needs owner decision X"
  agent-kanban pause 12 W97 --until "+30m" --note "429 resets 03:30"
  agent-kanban hb W97 --task 12 --note "running tests"
  agent-kanban show 12 | agents
  agent-kanban context [--json]
  agent-kanban board list|show|add-lane|rename
  agent-kanban jira status|projects|statuses|map|unmap   # the board's Jira link (remote mode, your own Jira account)
  agent-kanban jira import PROJ-123 [--parent] [--lane L]   # a Jira issue as one anchor task
  agent-kanban jira retry ID   # queue a failed / waiting Jira push again
  agent-kanban doctor [--json]
  agent-kanban gc [--dry-run] [--json]   # retention: archive old closed tasks, trim heartbeats
  agent-kanban worktree bind PATH --agent W97 --task 42   # enable hooks for that directory
  agent-kanban hooks install [--config-dir ~/.claude]     # add the Claude Code hooks
  agent-kanban migrate [--json]   # apply pending schema migrations (the schema is created on first use too)
  agent-kanban service install|uninstall|status
  agent-kanban mcp          # run the MCP server over stdio
  agent-kanban serve [--port N]   # run the web board (default KANBAN_PORT or 8765)
  agent-kanban login --url https://agents.example.com [--token-stdin]   # remote mode: browser sign-in (or API token)
  agent-kanban logout | whoami

The database is PostgreSQL: set KANBAN_DATABASE_URL (or [storage] database_url in config.toml).
Remote mode (KANBAN_URL + KANBAN_TOKEN, or `login`) talks to a hosted server over HTTPS instead: no database
driver or credentials needed; operator commands (gc, migrate, doctor, service, serve, mr-sync) stay local.
Global flags work before or after the subcommand: --db URL, --board NAME, --json.
Any of add/claim/update/done/block/pause accept --op-id <token>: a repeated
op-id returns the original result without a second effect (safe retries).
"""

import os
import sys

from agent_kanban import __version__


def _split_paths(s):
    """ "--paths a/*,b/**" -> ["a/*", "b/**"]; None/empty -> None (unset)."""
    if not s:
        return None
    return [p.strip() for p in s.split(",") if p.strip()]


def _worktree_rows(k, worktree, board_arg):
    """Every worktree binding: the board's record ({task, agent, path, status, board} from
    worktree_bindings) merged with what this repo's git worktrees carry on disk (their
    .agent-kanban.toml). The board record wins where both know a path."""
    rows = {}
    for b in k.worktree_bindings(board_arg):
        rows[b["worktree"]] = {
            "task": b["id"],
            "agent": b["assignee"] or "",
            "path": b["worktree"],
            "status": b["status"],
            "board": b["board"],
        }
    for s in worktree.scan_bindings():
        if s["path"] not in rows:
            rows[s["path"]] = {"task": s["task"], "agent": s["agent"], "path": s["path"]}
    return [rows[p] for p in sorted(rows)]


def _globals(p, suppress=False):
    """Add the shared flags. On subparsers, SUPPRESS keeps a value given on the
    main parser from being overwritten by the subparser default."""
    import argparse

    d = {"default": argparse.SUPPRESS} if suppress else {}
    p.add_argument(
        "--db", help="PostgreSQL URL (env KANBAN_DATABASE_URL); prefer the env var, argv is visible in ps", **d
    )
    p.add_argument("--board", help="board name, or '*' for all", **d)
    p.add_argument("--json", action="store_true", help="print JSON", **d)


def _parser():
    import argparse

    p = argparse.ArgumentParser(prog="agent-kanban")
    p.add_argument("--version", action="store_true", help="print version and exit")
    _globals(p)
    s = p.add_subparsers(dest="cmd")
    x = s.add_parser("list")
    _globals(x, suppress=True)
    x.add_argument("--lane")
    x.add_argument("--status")
    x.add_argument("--assignee")
    x.add_argument("--query", help="only tasks whose title or description contains this text (case-insensitive)")
    x.add_argument("--blocker-kind", choices=list(_BLOCKER_KINDS), help="only blocked tasks with this blocker kind")
    x.add_argument("--all", action="store_true")
    x.add_argument(
        "--full",
        action="store_true",
        help="with --json, print the full task shape instead of a compact summary (paged at 100 by default; "
        "descriptions ship as previews unless --with-description)",
    )
    x.add_argument("--limit", type=int, help="page size (with --offset); a --full list defaults to 100")
    x.add_argument("--offset", type=int, default=0, help="skip this many matching tasks")
    x.add_argument("--fields", help="comma-separated fields to keep per task (with --json)")
    x.add_argument("--with-description", action="store_true", help="with --full, ship full descriptions, not previews")
    x.add_argument(
        "--format",
        choices=["json", "table"],
        default="json",
        help="with --json, 'table' prints {columns,rows} instead of one object per task (fewer tokens)",
    )
    x = s.add_parser("add")
    _globals(x, suppress=True)
    x.add_argument("title")
    x.add_argument("--desc", default="")
    x.add_argument("--lane", default="worker")
    x.add_argument("--repo", default="")
    x.add_argument("--prio", type=int, default=2)
    x.add_argument("--by", default="MAIN")
    x.add_argument("--assignee", default="")
    x.add_argument("--status", default="todo")
    x.add_argument("--op-id")
    x.add_argument("--depends-on", help="comma-separated task ids that must be done first")
    x.add_argument("--parent", type=int, help="parent task id (epic > story/task/bug > subtask)")
    x.add_argument(
        "--type",
        help="epic, story, task, bug or subtask; default follows --parent (none/epic: task, otherwise subtask)",
    )
    x = s.add_parser("claim")
    _globals(x, suppress=True)
    x.add_argument("agent")
    x.add_argument("--id", type=int)
    x.add_argument("--lane")
    x.add_argument("--lease", type=int, help="lease seconds override (default KANBAN_LEASE_SECS or 1200)")
    x.add_argument("--op-id")
    x.add_argument("--full", action="store_true", help="print the full task (with events) instead of a compact summary")
    x.add_argument(
        "--force",
        action="store_true",
        help="steal a claimed/in_progress/waiting_ci task whose lease has expired from its current assignee",
    )
    x.add_argument("--repo", help="repo this claim touches, for the overlap warning")
    x.add_argument("--paths", help="comma-separated glob list this claim touches, for the overlap warning")
    x.add_argument(
        "--worktree", help="bind this directory (a git worktree) to the claim and write its .agent-kanban.toml"
    )
    x.add_argument("--note", help="required with --force: why this expired-lease task is being stolen")
    x = s.add_parser("update")
    _globals(x, suppress=True)
    x.add_argument("id", type=int)
    x.add_argument("agent")
    x.add_argument("--status")
    x.add_argument("--note")
    x.add_argument("--mr")
    x.add_argument("--link")
    x.add_argument("--report")
    x.add_argument("--assignee")
    x.add_argument("--prio", type=int)
    x.add_argument("--lane", help="move to another lane; only orchestrator/owner roles may do this")
    x.add_argument("--repo", help="repo this task touches, for the overlap warning")
    x.add_argument("--paths", help="comma-separated glob list this task touches, for the overlap warning")
    x.add_argument("--type", help="change the issue type (must fit its parent and children)")
    x.add_argument("--blocker-kind", choices=list(_BLOCKER_KINDS), help="why the task is blocked (blocked tasks only)")
    x.add_argument(
        "--worktree", help="bind this directory (a git worktree) to the task and write its .agent-kanban.toml"
    )
    x.add_argument("--clear-worktree", action="store_true", help="unbind the task's worktree")
    x.add_argument("--op-id")
    x.add_argument(
        "--force",
        action="store_true",
        help="override a `done` block from an open/failed-pipeline MR (requires --note as the reason)",
    )
    x = s.add_parser("move", help="move a task to another lane (orchestrator/owner only)")
    _globals(x, suppress=True)
    x.add_argument("id", type=int)
    x.add_argument("agent")
    x.add_argument("--lane", required=True)
    x.add_argument("--op-id")
    x.add_argument(
        "--force",
        action="store_true",
        help="override a `done` block from an open/failed-pipeline MR (requires --note as the reason)",
    )
    for name in ("done", "block"):
        x = s.add_parser(name)
        _globals(x, suppress=True)
        x.add_argument("id", type=int)
        x.add_argument("agent")
        x.add_argument("--note")
        x.add_argument("--report")
        x.add_argument("--mr")
        x.add_argument("--link")
        x.add_argument("--op-id")
        if name == "done":
            x.add_argument(
                "--force",
                action="store_true",
                help="override a block from an open/failed-pipeline MR (requires --note as the reason)",
            )
        if name == "block":
            x.add_argument(
                "--blocker-kind",
                choices=list(_BLOCKER_KINDS),
                help="why it is blocked: decision, credential, external, upstream or infra",
            )
    x = s.add_parser("pause")
    _globals(x, suppress=True)
    x.add_argument("id", type=int)
    x.add_argument("agent")
    x.add_argument("--until", required=True, help='"HH:MM", ISO datetime, or "+30m"')
    x.add_argument("--note")
    x.add_argument("--op-id")
    x = s.add_parser("hb")
    _globals(x, suppress=True)
    x.add_argument("agent")
    x.add_argument("--task", type=int)
    x.add_argument("--note")
    x = s.add_parser("show")
    _globals(x, suppress=True)
    x.add_argument("id", type=int)
    x.add_argument("--compact", action="store_true", help="print a compact summary instead of the full task")
    x.add_argument("--events-limit", type=int, default=30, dest="events_limit")
    x = s.add_parser("agents")
    _globals(x, suppress=True)
    x.add_argument("--all", action="store_true", help="also show agents idle >24h with no open task")
    x.add_argument(
        "--full", action="store_true", help="with --json, print the full row shape instead of a compact summary"
    )
    x = s.add_parser("context")
    _globals(x, suppress=True)
    x = s.add_parser("board")
    _globals(x, suppress=True)
    bs = x.add_subparsers(dest="board_cmd", required=True)
    y = bs.add_parser("list")
    _globals(y, suppress=True)
    y = bs.add_parser("show")
    _globals(y, suppress=True)
    y.add_argument("name")
    y = bs.add_parser("add-lane")
    _globals(y, suppress=True)
    y.add_argument("name")
    y.add_argument("lane")
    y = bs.add_parser("rename")
    _globals(y, suppress=True)
    y.add_argument("old")
    y.add_argument("new")
    y.add_argument("--as", dest="as_agent", default="OWNER")
    y = bs.add_parser("set-wip", help="set or clear a lane's WIP limit on a board")
    _globals(y, suppress=True)
    y.add_argument("name")
    y.add_argument("lane")
    y.add_argument("limit", type=int, nargs="?")
    y.add_argument("--clear", action="store_true", help="remove the lane's WIP limit")
    y = bs.add_parser("wip", help="list a board's WIP limits")
    _globals(y, suppress=True)
    y.add_argument("name")
    y = bs.add_parser("set-description", help="set or clear a board's description")
    _globals(y, suppress=True)
    y.add_argument("name")
    y.add_argument("text", nargs="?")
    y.add_argument("--clear", action="store_true", help="clear the description")
    x = s.add_parser("jira", help="the board's Jira link (served remotely, with your own Jira account)")
    _globals(x, suppress=True)
    jsub = x.add_subparsers(dest="jira_cmd", required=True)
    y = jsub.add_parser("status", help="show the board's Jira project and status mapping")
    _globals(y, suppress=True)
    y = jsub.add_parser("projects", help="list the Jira projects your Jira account can see")
    _globals(y, suppress=True)
    y = jsub.add_parser("statuses", help="list a Jira project's statuses (default: the board's project)")
    _globals(y, suppress=True)
    y.add_argument("--project", help="Jira project key, e.g. PROJ")
    y = jsub.add_parser("map", help="connect the board to a Jira project and map kanban statuses (board admins)")
    _globals(y, suppress=True)
    y.add_argument("--project", help="Jira project key (default: the project the board is connected to)")
    y.add_argument("--done", required=True, help="Jira status id for done (required)")
    y.add_argument("--cancelled", help="Jira status id for cancelled")
    y.add_argument("--review", help="Jira status id for review")
    y.add_argument("--no-comment", action="store_true", help="do not comment on the Jira issue when the task is done")
    y = jsub.add_parser("unmap", help="disconnect the board from Jira (board admins)")
    _globals(y, suppress=True)
    y = jsub.add_parser("import", help="import a Jira issue as one anchor task (again: the same task)")
    _globals(y, suppress=True)
    y.add_argument("key", help="Jira issue key, e.g. PROJ-123")
    y.add_argument("--parent", action="store_true", help="import as a parent: add the work as children (--parent ID)")
    y.add_argument("--lane", default="worker")
    y = jsub.add_parser("retry", help="queue a task's failed or waiting Jira push again")
    _globals(y, suppress=True)
    y.add_argument("id", type=int)
    x = s.add_parser("mcp")
    _globals(x, suppress=True)
    x = s.add_parser("serve")
    _globals(x, suppress=True)
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--host", default=None, help="bind address (default 127.0.0.1)")
    x.add_argument(
        "--allow-host",
        action="append",
        default=None,
        dest="allow_host",
        help="Host header to accept in addition to loopback (repeatable), e.g. kanban.example.com[:port]",
    )
    x = s.add_parser("doctor")
    _globals(x, suppress=True)
    x = s.add_parser("migrate")
    _globals(x, suppress=True)
    x = s.add_parser("mr-sync", help="refresh GitLab MR state/pipeline for every open task's linked MRs")
    _globals(x, suppress=True)
    x = s.add_parser("gc", help="archive old closed tasks, trim heartbeats, forget idle agents")
    _globals(x, suppress=True)
    x.add_argument("--dry-run", action="store_true")
    x = s.add_parser(
        "login",
        help="remote mode: sign in through the browser (or save an API token) and keep it in config.toml (0600)",
    )
    x.add_argument("--url", required=True, help="server URL, e.g. https://kanban.example.com")
    x.add_argument("--token", help="API token (visible in ps; prefer --token-stdin)")
    x.add_argument("--token-stdin", action="store_true", help="read the token from the first line of stdin")
    x.add_argument("--no-verify", action="store_true", help="save without checking the credentials against the server")
    x.add_argument("--no-browser", action="store_true", help="print the sign-in URL instead of opening a browser")
    _globals(x, suppress=True)
    x = s.add_parser("logout", help="remote mode: remove the saved server and token")
    _globals(x, suppress=True)
    x = s.add_parser("whoami", help="remote mode: who the server thinks you are")
    _globals(x, suppress=True)
    x = s.add_parser("hook", help="Claude Code hook entry point (reads the hook JSON on stdin)")
    x.add_argument("event", choices=list(_HOOK_EVENTS))
    # the marker flag the installed command carries (hooks.MARKER_FLAG): accepted, ignored
    x.add_argument("--agent-kanban-hook", action="store_true", help=argparse.SUPPRESS)
    x = s.add_parser("hooks", help="install/uninstall the Claude Code hooks in a settings.json")
    _globals(x, suppress=True)
    hs = x.add_subparsers(dest="hooks_cmd", required=True)
    for name in ("install", "uninstall"):
        y = hs.add_parser(name)
        _globals(y, suppress=True)
        y.add_argument("--config-dir", default=None, help="Claude config dir (default ~/.claude)")
        y.add_argument("--dry-run", action="store_true")
    x = s.add_parser("worktree", help="bind a directory to an agent + task for the hooks")
    _globals(x, suppress=True)
    ws = x.add_subparsers(dest="worktree_cmd", required=True)
    y = ws.add_parser("bind")
    _globals(y, suppress=True)
    y.add_argument("path")
    y.add_argument("--agent", required=True)
    y.add_argument("--task", type=int, required=True)
    y = ws.add_parser("unbind")
    _globals(y, suppress=True)
    y.add_argument("path")
    y = ws.add_parser("show", help="show the binding at PATH, or every binding without one")
    _globals(y, suppress=True)
    y.add_argument("path", nargs="?", default=None)
    y = ws.add_parser("gc", help="list (or with --apply, remove) worktrees of done tasks whose branch is merged")
    _globals(y, suppress=True)
    y.add_argument("--apply", action="store_true", help="actually remove them; without it, only list")
    x = s.add_parser("service")
    _globals(x, suppress=True)
    ss = x.add_subparsers(dest="service_cmd", required=True)
    y = ss.add_parser("install")
    _globals(y, suppress=True)
    y.add_argument("--port", type=int, default=None)
    y.add_argument("--host", default=None, help="bind address passed to `serve` (default 127.0.0.1)")
    y.add_argument(
        "--allow-host",
        action="append",
        default=None,
        dest="allow_host",
        help="Host header to accept in addition to loopback (repeatable), passed to `serve`",
    )
    y.add_argument("--force", action="store_true")
    y.add_argument("--dry-run", action="store_true")
    y = ss.add_parser("uninstall")
    _globals(y, suppress=True)
    y.add_argument("--dry-run", action="store_true")
    y = ss.add_parser("status")
    _globals(y, suppress=True)
    return p


_HOOK_EVENTS = ("post-tool-use", "session-end")
# Mirrors core.BLOCKER_KINDS (pinned equal by tests/test_blocker_kind.py): the parser runs before core
# is imported, and a new import here would need classifying in remote.CLIENT_MODULES.
_BLOCKER_KINDS = ("decision", "credential", "external", "upstream", "infra")


def _hook(event):
    """Run a hook without ever failing the Claude tool call: always exit 0, and
    give up after hooks.timeout_secs (default 3) so a busy DB can't stall it."""
    import threading

    from agent_kanban import config
    from agent_kanban.client import hooks

    data = sys.stdin.read()
    t = threading.Thread(target=hooks.run, args=(event, data), daemon=True)
    t.start()
    t.join(config.setting("hooks", "timeout_secs", 3, cast=float))
    if t.is_alive():
        hooks._log(f"{event}: timed out")
    sys.stdout.flush()
    os._exit(0)


def _print_jira_board(out):
    if not out["connected"]:
        print(
            f"board {out['board']}: not connected to Jira" + ("" if out["enabled"] else " (Jira is off on the server)")
        )
        return
    print(f"board {out['board']}: Jira project {out['project_key']}")
    for status, target in sorted(out["status_map"].items()):
        print(f"  {status:<10} -> {target.get('name') or '?'} (id {target.get('id')})")
    print(f"  comment on done: {'yes' if out['comment_on_done'] else 'no'}")


def _jira(a, k, boards, as_json, board_arg):
    """`agent-kanban jira ...`: every call goes to core (remote: /api/rpc) with the board resolved here."""
    sub = a.jira_cmd
    board = boards.resolve(board_arg)[0] if sub not in ("projects", "retry") else None
    if board == "*":
        raise ValueError("give one board (--board NAME), not '*'")
    if sub == "status":
        out = k.jira_board(board)
        if as_json:
            print(k.dumps(out))
        else:
            _print_jira_board(out)
    elif sub == "projects":
        rows = k.jira_projects()
        if as_json:
            print(k.dumps(rows))
        else:
            for p in rows:
                print(f"{p.get('key', ''):<12} {p.get('name', '')}")
            print(f"{len(rows)} project(s)")
    elif sub == "statuses":
        out = k.jira_statuses(board, a.project)
        if as_json:
            print(k.dumps(out))
        else:
            print(f"project {out['project_key']}:")
            for st in out["statuses"]:
                cat = f"  [{st['category']}]" if st.get("category") else ""
                print(f"  {st.get('id', ''):<10} {st.get('name', '')}{cat}")
    elif sub == "map":
        project = a.project or k.jira_board(board)["project_key"]
        if not project:
            raise ValueError(f"board {board!r} is not connected to Jira yet: pass --project KEY")
        status_map = {"done": a.done}
        if a.cancelled:
            status_map["cancelled"] = a.cancelled
        if a.review:
            status_map["review"] = a.review
        out = k.jira_board_set(board, project, status_map, not a.no_comment)
        if as_json:
            print(k.dumps(out))
        else:
            _print_jira_board(out)
    elif sub == "unmap":
        out = k.jira_board_remove(board)
        print(k.dumps(out) if as_json else ("ok" if out["removed"] else f"board {board!r} was not connected to Jira"))
    elif sub == "import":
        out = k.jira_import(board, a.key, "parent" if a.parent else "single", a.lane)
        if as_json:
            print(k.dumps(out))
        elif out["created"]:
            print(f"created #{out['id']} from {out['issue_key']} ({out['mode']})")
        else:
            print(f"{out['issue_key']} is already #{out['id']}")
    elif sub == "retry":
        out = k.jira_retry(a.id)
        print(k.dumps(out) if as_json else f"queued #{out['id']}: {out['issue_key']} {out['pending']}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # The installed hook command carries a marker flag (hooks.MARKER_FLAG) so the entry stays
    # recognisable in settings.json whatever the program is called. It is not an argument of the
    # hook itself: drop it before anything else.
    argv = [a for a in argv if a != "--agent-kanban-hook"]
    if len(argv) == 2 and argv[0] == "hook" and argv[1] in _HOOK_EVENTS:
        return _hook(argv[1])  # before argparse: runs on every Claude tool call
    a = _parser().parse_args(argv)
    if a.version:
        print(f"agent-kanban {__version__}")
        return
    if not a.cmd:
        _parser().print_help()
        sys.exit(2)
    if a.cmd == "hook":
        return _hook(a.event)
    if a.cmd in ("login", "logout", "whoami"):
        from agent_kanban.client import remote

        sys.exit(remote.main(a))
    # Global flags become env vars BEFORE core is imported/called.
    if getattr(a, "db", None):
        os.environ["KANBAN_DATABASE_URL"] = a.db
    if getattr(a, "board", None):
        os.environ["KANBAN_BOARD"] = a.board

    from agent_kanban import config
    from agent_kanban import core as k
    from agent_kanban.auth import authz
    from agent_kanban.client import remote
    from agent_kanban.core import boards

    if a.cmd not in ("mcp", "serve"):
        # Operator commands talk to the database directly (they hold its credentials), so they run as
        # SYSTEM even under KANBAN_AUTH=required. The MCP stdio server and the web server do not: each
        # request/call there needs its own principal.
        authz.set_current(authz.system())
    as_json = getattr(a, "json", False)
    board_arg = getattr(a, "board", None)
    try:
        if remote.configured():
            if a.cmd in remote.LOCAL_ONLY_COMMANDS:
                raise ValueError(
                    f"`{a.cmd}` works on the database directly, so it is not available in remote mode "
                    f"({remote.ENV_URL} or [remote] url is set); run it on the server, or `agent-kanban logout`"
                )
            if a.cmd not in ("mcp", "hooks"):
                rc = remote.from_config()  # same call surface as core: everything below is unchanged
                k, boards = rc, rc.boards
        if a.cmd == "list":
            paged = a.limit is not None or a.full
            eff_limit = a.limit if a.limit is not None else (k.LIST_PAGE_DEFAULT if paged else None)
            rows = k.list_tasks(
                a.status,
                a.lane,
                a.assignee,
                a.all,
                board=board_arg,
                q=a.query or None,
                blocker_kind=a.blocker_kind,
                limit=eff_limit,
                offset=a.offset,
            )
            total = (
                k.count_tasks(
                    a.status, a.lane, a.assignee, a.all, board=board_arg, q=a.query or None, blocker_kind=a.blocker_kind
                )
                if paged
                else None
            )
            if as_json:
                items = rows if a.full else [k.compact_list_item(t) for t in rows]
                if a.full and not a.with_description:
                    items = k.preview_descriptions(items)
                if a.fields:
                    items = k.project_fields(items, a.fields.split(","))
                if a.format == "table":  # one minified line: the point of the table is fewer tokens
                    import json

                    payload = k.list_table(items, a.full)
                    if paged:
                        payload = {"tasks": payload, "total": total, "limit": eff_limit, "offset": a.offset}
                    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str))
                elif paged:
                    print(k.dumps({"tasks": items, "total": total, "limit": eff_limit, "offset": a.offset}))
                else:
                    print(k.dumps(items))
            else:
                star = board_arg == "*" or os.environ.get("KANBAN_BOARD") == "*"
                for t in rows:
                    print(
                        f"#{t['id']:<4} "
                        + (f"[{t['board']}] " if star else "")
                        + f"[{t['status']:<11}] p{t['priority']} {t['lane']:<7} {t['assignee'] or '-':<8} {t['title']}"
                        + (f"  ({t['mrs']})" if t["mrs"] else "")
                    )
                if paged:
                    print(f"showing {len(rows)} of {total} task(s); page with --offset {a.offset + len(rows)}")
                else:
                    print(f"{len(rows)} task(s)")
        elif a.cmd == "add":
            t = k.add_task(
                a.title,
                a.desc,
                a.lane,
                a.repo,
                a.prio,
                a.by,
                a.assignee,
                a.status,
                op_id=a.op_id,
                board=board_arg,
                depends_on=[int(i) for i in a.depends_on.split(",")] if a.depends_on else None,
                parent_id=a.parent,
                type=a.type,
            )
            print(k.dumps(t) if as_json else f"created #{t['id']}")
        elif a.cmd == "claim":
            wt_path = os.path.abspath(a.worktree) if a.worktree else ""
            if wt_path and not os.path.isdir(wt_path):
                raise ValueError(f"not a directory: {a.worktree}")
            t = k.claim(
                a.agent,
                a.id,
                a.lane,
                lease_secs=a.lease,
                op_id=a.op_id,
                board=board_arg,
                force=a.force,
                repo=a.repo,
                paths=_split_paths(a.paths),
                worktree=wt_path,
                note=a.note,
            )
            if not t:
                print("no todo task available")
            else:
                if wt_path:
                    from agent_kanban.client import worktree as _wt

                    _wt.bind(wt_path, a.agent, t["id"], board=board_arg, core=k)
                print(k.dumps(t if a.full else k.compact(t)))
        elif a.cmd == "update":
            if a.clear_worktree and a.worktree is not None:
                raise ValueError("give --worktree or --clear-worktree, not both")
            wt_path = os.path.abspath(a.worktree) if a.worktree else ""
            if wt_path and not os.path.isdir(wt_path):
                raise ValueError(f"not a directory: {a.worktree}")
            out = k.update(
                a.id,
                a.agent,
                a.status,
                a.note,
                a.mr,
                a.report,
                a.assignee,
                priority=a.prio,
                op_id=a.op_id,
                link=a.link,
                lane=a.lane,
                force=a.force,
                repo=a.repo,
                paths=_split_paths(a.paths),
                type=a.type,
                worktree="" if a.clear_worktree else (wt_path or None),
                blocker_kind=a.blocker_kind,
            )
            if wt_path:
                from agent_kanban.client import worktree as _wt

                _wt.bind(wt_path, a.agent, a.id, board=board_arg, core=k)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "move":
            out = k.update(a.id, a.agent, op_id=a.op_id, lane=a.lane)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "done":
            out = k.update(a.id, a.agent, "done", a.note, a.mr, a.report, op_id=a.op_id, link=a.link, force=a.force)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "block":
            out = k.update(
                a.id,
                a.agent,
                "blocked",
                a.note,
                a.mr,
                a.report,
                op_id=a.op_id,
                link=a.link,
                blocker_kind=a.blocker_kind,
            )
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "pause":
            out = k.pause(a.id, a.agent, a.until, a.note, op_id=a.op_id)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "hb":
            out = k.heartbeat(a.agent, a.task, a.note)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "show":
            t = k.get_task(a.id, a.events_limit)
            print(k.dumps(k.compact(t) if a.compact else t))
        elif a.cmd == "agents":
            rows = k.agents(board=board_arg)
            shown = rows if a.all or a.full else [g for g in rows if not k.agent_is_idle(g)]
            if as_json:
                print(k.dumps(shown if a.full else [k.compact_agent(g) for g in shown]))
            else:
                for g in shown:
                    print(
                        f"{g['name']:<10} task=#{g['task_id']} age={g['age_secs']}s "
                        f"{'STALE' if g['stale'] else 'ok'} {g['note'] or ''}"
                    )
                if len(shown) < len(rows):
                    print(f"({len(rows) - len(shown)} idle agent(s) hidden; --all to show)")
        elif a.cmd == "context":
            print(k.dumps(k.context(board_arg)))
        elif a.cmd == "board":
            if a.board_cmd == "list":
                rows = boards.list_boards()
                if as_json:
                    print(k.dumps(rows))
                else:
                    for b in rows:
                        counts = ", ".join(f"{s}:{n}" for s, n in sorted(b["counts"].items()))
                        print(f"{b['name']:<20} lanes={','.join(b['lanes'])}  {counts or 'no tasks'}")
            elif a.board_cmd == "show":
                rows = {b["name"]: b for b in boards.list_boards()}
                if a.name not in rows:
                    raise ValueError(f"board {a.name!r} does not exist")
                print(k.dumps(rows[a.name]))
            elif a.board_cmd == "add-lane":
                out = boards.add_lane(a.name, a.lane)
                print(f"ok: board {out['board']} lanes={','.join(out['lanes'])}")
            elif a.board_cmd == "rename":
                boards.rename_board(a.old, a.new, a.as_agent)
                print("ok")
            elif a.board_cmd == "set-wip":
                if a.limit is None and not a.clear:
                    raise ValueError("give a limit, or --clear to remove it")
                out = boards.set_wip(a.name, a.lane, None if a.clear else a.limit)
                print(k.dumps(out) if as_json else f"ok: board {out['board']} wip_limits={out['wip_limits']}")
            elif a.board_cmd == "wip":
                out = boards.list_wip(a.name)
                if as_json:
                    print(k.dumps(out))
                elif out["wip_limits"]:
                    print(
                        f"board {out['board']}: "
                        + ", ".join(f"{ln}={n}" for ln, n in sorted(out["wip_limits"].items()))
                    )
                else:
                    print(f"no WIP limits on board {out['board']!r}")
            elif a.board_cmd == "set-description":
                if a.clear and a.text is not None:
                    raise ValueError("give the description text or --clear, not both")
                if a.text is None and not a.clear:
                    raise ValueError("give the description text, or --clear to remove it")
                boards.update_board(a.name, description="" if a.clear else a.text)
                print("ok")
        elif a.cmd == "jira":
            _jira(a, k, boards, as_json, board_arg)
        elif a.cmd == "gc":
            from agent_kanban.storage import gc

            out = gc.run(dry_run=a.dry_run)
            if as_json:
                print(k.dumps(out))
            else:
                verb = "would remove" if a.dry_run else "removed"
                c = out["counts"]
                print(f"{out['db']}: {verb} " + (", ".join(f"{n}={v}" for n, v in c.items()) or "nothing"))
        elif a.cmd == "hooks":
            from agent_kanban.client import hooks

            cfg_dir = os.path.expanduser(a.config_dir or "~/.claude")
            path = os.path.join(cfg_dir, "settings.json")
            if a.hooks_cmd == "install":
                import shutil

                exe = shutil.which("agent-kanban") or f"{sys.executable} -m agent_kanban"
                out = hooks.install(path, exe, dry_run=a.dry_run)
            else:
                out = hooks.uninstall(path, dry_run=a.dry_run)
            if as_json or a.dry_run:
                print(k.dumps(out.get("hooks", {})))
            print(f"{'would update' if a.dry_run else 'updated'} {path}", file=sys.stderr)
        elif a.cmd == "worktree":
            from agent_kanban.client import worktree

            if a.worktree_cmd == "bind":
                out = worktree.bind(a.path, a.agent, a.task, core=k)
                print(k.dumps(out) if as_json else f"ok: {out['path']}")
            elif a.worktree_cmd == "unbind":
                out = worktree.unbind(a.path)
                print(k.dumps(out) if as_json else f"ok: {out['path']}")
            elif a.worktree_cmd == "show" and a.path is not None:
                print(k.dumps(worktree.find_binding(a.path)))
            elif a.worktree_cmd == "show":
                rows = _worktree_rows(k, worktree, board_arg)
                if as_json:
                    print(k.dumps(rows))
                elif rows:
                    for r in rows:
                        # the format a sweep greps for: task, agent, path, then the state
                        print(
                            f"#{r['task']} {r['agent'] or '-'} {r['path']}"
                            + (f" ({r['status']})" if r.get("status") else "")
                        )
                else:
                    print("no worktree bindings")
            elif a.worktree_cmd == "gc":
                if remote.configured():
                    raise ValueError(
                        "`worktree gc` removes directories on this machine, so it is not available in remote "
                        "mode; run it where the worktrees are"
                    )
                removed = skipped = 0
                for r in _worktree_rows(k, worktree, board_arg):
                    if r.get("status") not in ("done", "cancelled"):
                        continue
                    path = r["path"]
                    if not os.path.isdir(path):
                        print(f"skip #{r['task']} {path}: no such directory")
                        skipped += 1
                        continue
                    if not worktree.is_clean(path):
                        print(f"skip #{r['task']} {path}: uncommitted changes")
                        skipped += 1
                        continue
                    target = worktree.default_target(path)
                    if not target or not worktree.is_merged(path, target):
                        print(f"skip #{r['task']} {path}: not merged into {target or 'the default branch'}")
                        skipped += 1
                        continue
                    if not a.apply:
                        print(f"would remove #{r['task']} {path} (clean, merged into {target})")
                        continue
                    main = (worktree.worktree_roots(path) or [None])[0]
                    if main is None or not worktree.remove_worktree(main, path):
                        print(f"skip #{r['task']} {path}: git worktree remove failed")
                        skipped += 1
                        continue
                    try:
                        # MAIN (not the assignee's name): a done task may have no assignee left, and a
                        # worker name would fail the update rules after the directory is already gone.
                        k.update(r["task"], r["agent"] or "MAIN", worktree="")
                        print(f"removed #{r['task']} {path}")
                    except ValueError as e:
                        print(f"removed #{r['task']} {path} (clearing its binding failed: {e})")
                    removed += 1
                print(f"{removed} removed, {skipped} skipped" + ("" if a.apply else " (dry run; --apply to remove)"))
        elif a.cmd == "migrate":
            from agent_kanban.storage import db as _db

            where = _db.describe()
            before, after = _db.migrate()
            if as_json:
                print(k.dumps({"db": where, "before": before, "after": after}))
            elif before == after:
                print(f"{where}: already at schema_version {after}")
            else:
                print(f"migrated {where}: schema_version {before} -> {after}")
        elif a.cmd == "mr-sync":
            from agent_kanban.integrations import mr_sync

            out = mr_sync.run(board=board_arg)
            if as_json:
                print(k.dumps(out))
            elif not out["ok"]:
                print(f"skipped: {out['reason']}")
            else:
                print(f"checked={out['checked']} changed={out['changed']} skipped={out['skipped']}")
        elif a.cmd == "doctor":
            from agent_kanban.client.doctor import main as doctor_main

            sys.exit(doctor_main(json_out=as_json))
        elif a.cmd == "service":
            from agent_kanban.client.service import main as service_main

            sys.exit(service_main(a))
        elif a.cmd == "mcp":
            from agent_kanban.client.mcp_server import main as mcp_main

            mcp_main()
        elif a.cmd == "serve":
            from agent_kanban.server.app import main as serve_main

            serve_main(
                a.port if a.port is not None else config.setting("server", "port", 8765, env="KANBAN_PORT"),
                a.host
                if a.host is not None
                else config.setting("server", "host", "127.0.0.1", env="KANBAN_HOST", cast=str),
                a.allow_host,
            )
    except Exception as e:
        # Bad input and database trouble (driver missing, server down, pool timeout) are
        # user-facing errors; anything else is a bug and keeps its traceback.
        if not (
            isinstance(e, (ValueError, RuntimeError, ConnectionError))
            or type(e).__module__.split(".")[0].startswith("psycopg")
        ):
            raise
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()

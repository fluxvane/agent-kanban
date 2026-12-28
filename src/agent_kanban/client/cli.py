#!/usr/bin/env python3
"""Kanban CLI (same functions as the MCP server). Examples:
  agent-kanban list [--lane worker|standin|owner] [--all] [--board NAME|*] [--json [--full] [--format table]]
  agent-kanban add "title" --desc "..." --lane worker --repo be-app --prio 1
  agent-kanban add "later" --status backlog   # planned work: never claimed until `update N MAIN --status todo`
  agent-kanban claim W97 [--id 12] [--lane worker] [--lease 1800]
  agent-kanban update 12 W97 --status in_progress --note "building"
  agent-kanban update 12 W97 --mr be-app!1492
  agent-kanban move 12 MAIN --lane standin   # or: update 12 MAIN --lane standin (orchestrator/owner only)
  agent-kanban done 12 W97 --report "MR !1492 green"
  agent-kanban block 12 W97 --note "needs owner decision X"
  agent-kanban pause 12 W97 --until "+30m" --note "429 resets 03:30"
  agent-kanban hb W97 --task 12 --note "running tests"   # or: hb 12 W97
  agent-kanban show 12 | get 12 | agents   # show/get are aliases; --full for events
  agent-kanban context [--json]
  agent-kanban board list|show|add-lane|rename
  agent-kanban doc list [--kind plan] | doc show SLUG [--section "Steps"]   # the board's shared docs
  agent-kanban doc push plan.md --kind plan --task 12 | doc export ./docs-export
  agent-kanban release add v1 --date 2026-03-31 --goal "Sharing" | release list | release show v1
  agent-kanban release update v1 --task 12 --with-children | release update v1 --status released
  agent-kanban update 12 MAIN --release v1   # or: add "title" --release v1; list --release v1
  agent-kanban repo link acme/team/be-app --board acme   # lets that board resolve be-app!12 (also: unlink, list)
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
driver or credentials needed; operator commands (gc, migrate, doctor, service, serve, mr-sync, repo) stay local.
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
    x.add_argument("--status", help="only this status; default: active tasks (use `--status backlog` for the backlog)")
    x.add_argument("--assignee")
    x.add_argument("--query", help="only tasks whose title or description contains this text (case-insensitive)")
    x.add_argument("--blocker-kind", choices=list(_BLOCKER_KINDS), help="only blocked tasks with this blocker kind")
    x.add_argument("--all", action="store_true")
    x.add_argument("--release", help="only the cards of this release")
    x.add_argument(
        "--full",
        action="store_true",
        help="with --json, print the full task shape instead of a compact summary (paged at 100 by default; "
        "descriptions ship as previews unless --with-description)",
    )
    x.add_argument("--limit", type=int, help="page size (with --offset); default 100")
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
    x.add_argument(
        "--status",
        default="todo",
        help="todo (default), or backlog to park planned work that no agent picks up until it moves to todo, "
        "or human for a task a person has to do; "
        "with --assignee also claimed or in_progress",
    )
    x.add_argument("--op-id")
    x.add_argument("--release", help="put the new task into this release")
    x.add_argument("--due", metavar="YYYY-MM-DD", help="the deadline of the task")
    x.add_argument("--depends-on", help="comma-separated task ids that must be done first")
    x.add_argument("--parent", type=int, help="parent task id (epic > story/task/bug > subtask)")
    x.add_argument(
        "--type",
        help="epic, story, task, bug or subtask; default follows --parent (none/epic: task, otherwise subtask)",
    )
    x = s.add_parser("claim")
    _globals(x, suppress=True)
    x.add_argument("agent")
    # second positional so both `claim W97 12` and `claim 12 W97` work (folded into --id)
    x.add_argument("id_or_agent", nargs="?", help=argparse.SUPPRESS)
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
    x.add_argument("id")
    x.add_argument("agent")
    x.add_argument("--status")
    x.add_argument("--note")
    x.add_argument("--mr")
    x.add_argument("--link")
    x.add_argument("--report")
    x.add_argument("--assignee")
    x.add_argument("--prio", type=int)
    x.add_argument("--title", help="replace the title (the old one stays in the history)")
    x.add_argument("--desc", help='replace the description; "" clears it (the old one stays in the history)')
    x.add_argument("--parent", type=int, help="move under another task (epic > story/task/bug > subtask)")
    x.add_argument("--clear-parent", action="store_true", help="detach the task from its parent")
    x.add_argument("--lane", help="move to another lane; only orchestrator/owner roles may do this")
    x.add_argument("--repo", help="repo this task touches, for the overlap warning")
    x.add_argument("--paths", help="comma-separated glob list this task touches, for the overlap warning")
    x.add_argument("--type", help="change the issue type (must fit its parent and children)")
    x.add_argument(
        "--depends-on", action="append", metavar="ID", help="add a dependency (repeatable or comma-separated)"
    )
    x.add_argument(
        "--remove-depends-on", action="append", metavar="ID", help="remove a dependency (repeatable or comma-separated)"
    )
    x.add_argument("--blocker-kind", choices=list(_BLOCKER_KINDS), help="why the task is blocked (blocked tasks only)")
    x.add_argument(
        "--worktree", help="bind this directory (a git worktree) to the task and write its .agent-kanban.toml"
    )
    x.add_argument("--clear-worktree", action="store_true", help="unbind the task's worktree")
    x.add_argument("--release", help="put the task into this release; '' takes it out")
    x.add_argument("--due", metavar="YYYY-MM-DD", help="set the deadline; '' clears it")
    x.add_argument("--with-children", action="store_true", help="with --release on an epic: add its open children too")
    x.add_argument("--op-id")
    x.add_argument(
        "--force",
        action="store_true",
        help="override a `done` block from an open/failed-pipeline MR (requires --note as the reason) "
        "or the required --blocker-kind",
    )
    x = s.add_parser("move", help="move a task to another lane (orchestrator/owner only)")
    _globals(x, suppress=True)
    x.add_argument("id")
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
        x.add_argument("id")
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
                help="why it is blocked: decision, credential, external, upstream or infra (required unless --force)",
            )
            x.add_argument("--force", action="store_true", help="block without --blocker-kind when urgent")
    x = s.add_parser("blocker-kind", help="record why several blocked tasks are blocked")
    _globals(x, suppress=True)
    x.add_argument("agent")
    x.add_argument("kind", choices=list(_BLOCKER_KINDS))
    x.add_argument("ids", type=int, nargs="+", metavar="id")
    x = s.add_parser("pause")
    _globals(x, suppress=True)
    x.add_argument("id")
    x.add_argument("agent")
    x.add_argument("--until", required=True, help='"HH:MM", ISO datetime, or "+30m"')
    x.add_argument("--note")
    x.add_argument("--op-id")
    x = s.add_parser("hb")
    _globals(x, suppress=True)
    x.add_argument("agent", nargs="?", help="agent name; inside a bound worktree it defaults to the binding")
    # second positional so both `hb W97 --task 12` and `hb 12 W97` work (folded into --task)
    x.add_argument("id_or_agent", nargs="?", help=argparse.SUPPRESS)
    x.add_argument("--task", type=int)
    x.add_argument("--note")
    for name, text in (("show", None), ("get", "alias of show: one task plus its recent events")):
        x = s.add_parser(name, help=text)
        _globals(x, suppress=True)
        x.add_argument("id", type=int)
        x.add_argument("--compact", action="store_true", help="compact summary (the default; kept for compatibility)")
        x.add_argument("--full", action="store_true", help="print the full task with its events instead of the summary")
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
    x = s.add_parser("doc", help="the board's shared docs: plans, decisions, notes")
    _globals(x, suppress=True)
    ds = x.add_subparsers(dest="doc_cmd", required=True)
    y = ds.add_parser("list", help="the board's docs, newest change first")
    _globals(y, suppress=True)
    y.add_argument("--kind", help="plan, decision or note")
    y.add_argument("--status", help="active (default), superseded, archived or all")
    y.add_argument("--task", type=int, help="only docs linked to this task")
    y.add_argument("--query", help="text the slug, title or body must contain")
    y = ds.add_parser("show", help="print a doc (a long one: its outline)")
    _globals(y, suppress=True)
    y.add_argument("slug")
    y.add_argument("--section", help="one section, by its number in the outline or its title")
    y.add_argument("--full", action="store_true", help="the whole text, however long")
    y.add_argument("--rev", type=int, help="an older revision")
    y = ds.add_parser("push", help="create or replace docs from Markdown files")
    _globals(y, suppress=True)
    y.add_argument("files", nargs="+")
    y.add_argument("--agent", help="who writes (default: the worktree binding, else MAIN)")
    y.add_argument("--kind", help="plan, decision or note (default for a new doc: note)")
    y.add_argument("--task", type=int, action="append", help="link this task (repeatable)")
    y.add_argument("--remove-task", type=int, action="append", help="unlink this task (repeatable)")
    y.add_argument("--base-rev", type=int, help="the revision your text replaces (default: `rev` in the file's header)")
    y.add_argument("--summary", help="what changed, for the history")
    y = ds.add_parser("export", help="write every doc of the board into a folder, as <slug>.md")
    _globals(y, suppress=True)
    y.add_argument("folder")
    y.add_argument("--force", action="store_true", help="overwrite files that differ")
    y = ds.add_parser("history", help="the revisions of a doc, newest first (read one: doc show SLUG --rev N)")
    _globals(y, suppress=True)
    y.add_argument("slug")
    y = ds.add_parser("delete", help="remove a doc with its whole history, for good")
    _globals(y, suppress=True)
    y.add_argument("slug")
    y.add_argument("--yes", action="store_true", help="really delete it")
    x = s.add_parser("release", help="the board's roadmap: releases and the cards in them")
    _globals(x, suppress=True)
    rl = x.add_subparsers(dest="release_cmd", required=True)
    y = rl.add_parser("list")
    _globals(y, suppress=True)
    y.add_argument("--status", help="planned, active, released, cancelled or all (default: all but cancelled)")
    y = rl.add_parser("show", help="counts per status, blocked cards, cards waiting outside the release")
    _globals(y, suppress=True)
    y.add_argument("name")
    for name in ("add", "update"):
        y = rl.add_parser(name)
        _globals(y, suppress=True)
        y.add_argument("name")
        if name == "update":
            y.add_argument("--name", dest="new_name", help="rename the release")
            y.add_argument("--remove-task", type=int, action="append", help="take this task out (repeatable)")
        y.add_argument("--start", help="first day YYYY-MM-DD, for its bar on the roadmap; '' clears it")
        y.add_argument("--date", help="target date YYYY-MM-DD; '' clears it")
        y.add_argument("--status", help="planned, active, released or cancelled")
        y.add_argument("--goal", help="a short goal")
        y.add_argument("--doc", help="slug of a doc of the board; '' unlinks it")
        y.add_argument("--task", type=int, action="append", help="put this task into the release (repeatable)")
        y.add_argument("--with-children", action="store_true", help="with an epic in --task: add its open children too")
        y.add_argument("--force", action="store_true", help="mark as released although cards are still open")
        y.add_argument("--agent", help="who writes (default: the worktree binding, else MAIN)")
        y.add_argument("--op-id")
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
    x = s.add_parser("repo", help="repositories linked to a board, so short MR refs (be-app!12) resolve")
    _globals(x, suppress=True)
    rs = x.add_subparsers(dest="repo_cmd", required=True)
    for name in ("link", "unlink", "list"):
        y = rs.add_parser(name)
        _globals(y, suppress=True)
        if name != "list":
            y.add_argument("repo", help="repository URL or full path (group/project)")
            y.add_argument("--provider", choices=["gitlab", "github"], help="for a path; default gitlab")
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


def _task_id(value):
    """The positive int in `value`, or None when it is not one (an agent name, empty, garbage)."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _bad_args(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def _normalize(a):
    """Accept both `ID AGENT` and `AGENT ID` everywhere a task id and an agent are given together.

    The documented order is ID AGENT (update/move/done/block/pause); claim and hb take the id as
    --id/--task, so for them a second positional is folded into that option. Agents typed the
    wrong order often enough that rejecting it costs more than accepting both."""
    if a.cmd in ("update", "move", "done", "block", "pause"):
        first, second = a.id, a.agent
        n1, n2 = _task_id(first), _task_id(second)
        if n1 is not None and n2 is not None:
            _bad_args(f"expected TASK_ID AGENT (either order), got two task ids: {first!r} {second!r}")
        if n1 is not None:
            a.id, a.agent = n1, second
        elif n2 is not None:
            a.id, a.agent = n2, first
        else:
            _bad_args(f"expected TASK_ID AGENT (either order), got {first!r} {second!r}")
        return
    if a.cmd in ("claim", "hb"):
        first, second = a.agent, getattr(a, "id_or_agent", None)
        attr = "id" if a.cmd == "claim" else "task"
        n = None
        if _task_id(first) is not None and _task_id(second) is not None:
            _bad_args(f"expected TASK_ID AGENT (either order), got two task ids: {first!r} {second!r}")
        if _task_id(first) is not None:
            if not second:
                _bad_args(f"expected TASK_ID AGENT (either order), got {first!r} alone")
            n, a.agent = int(first), second
        elif _task_id(second) is not None:
            n = int(second)
        if n is not None:
            cur = getattr(a, attr, None)
            if cur is not None and cur != n:
                _bad_args(f"two different task ids: {cur} and {n}")
            setattr(a, attr, n)


def _doc(a, k, board, as_json):
    """`agent-kanban doc ...`. Returns the exit status."""
    from agent_kanban.client import docfiles

    if a.doc_cmd == "list":
        out = k.list_docs(board=board, kind=a.kind, status=a.status, task_id=a.task, q=a.query or None)
        if as_json:
            print(k.dumps(out))
            return 0
        for d in out["docs"]:
            state = "" if d["status"] == "active" else f" [{d['status']}]"
            tasks = "".join(f" #{t}" for t in d["tasks"])
            print(f"{d['kind']:<8} {d['slug']}  {d['title']}{state}  (rev {d['rev']}, {d['age_days']}d ago){tasks}")
            for m in d.get("matches", []):
                print(f"    {m['line']}: {m['text']}")
        print(f"{out['total']} doc(s)")
    elif a.doc_cmd == "show":
        d = k.get_doc(a.slug, board=board, section=a.section, full=a.full, rev=a.rev)
        if as_json:
            print(k.dumps(d))
            return 0
        if d.get("notice"):
            print(f"> {d['notice']}\n")
        if d.get("work"):  # stderr: the output stays the doc itself
            left = "".join(f" #{t['id']}" for t in d["work"] if t["status"] not in ("done", "cancelled"))
            done = f"{d['progress']['done']}/{d['progress']['total']} tasks done"
            print(done + (f"; open:{left}" if left else ""), file=sys.stderr)
        cut = "body" in d and "outline" in d  # a long section: its start, and what is in it on stderr
        if "body" in d:
            sys.stdout.write(d["body"])
        else:
            print(f"{d['title']} (rev {d['rev']})")
        for s in d.get("outline", []):
            indent = "  " * max(0, s["level"] - 1)
            print(
                f"{s['n']:>4}  {indent}{s['title'] or '(before the first heading)'}  ({s['chars']} chars)",
                file=sys.stderr if cut else sys.stdout,
            )
        if cut:
            print("long section, only its start is shown: use --section N|TITLE or --full", file=sys.stderr)
        elif "outline" in d:
            print("long doc: use --section N|TITLE or --full")
    elif a.doc_cmd == "push":
        if a.base_rev is not None and len(a.files) > 1:
            raise ValueError("--base-rev goes with one file")
        agent = a.agent
        if not agent:
            from agent_kanban.client import worktree

            agent = (worktree.find_binding(os.getcwd()) or {}).get("agent") or "MAIN"
        results, failed = [], 0
        for path in a.files:
            try:
                out = docfiles.push(k, path, agent, board, a.kind, a.base_rev, a.summary, a.task, a.remove_task)
            except ValueError as e:  # the other files are independent of this one
                failed += 1
                print(f"error: {path}: {e}", file=sys.stderr)
                continue
            results.append({"file": path, **out})
            if not as_json:
                what = "created" if out["created"] else "updated" if out["changed"] else "unchanged"
                links = "".join(
                    f", {key} " + " ".join(f"#{t}" for t in out[key]) for key in ("linked", "unlinked") if out.get(key)
                )
                print(f"{what} {out['slug']} (rev {out['rev']}){links}")
            if out.get("redacted_lines"):
                lines = ", ".join(map(str, out["redacted_lines"]))
                print(f"warning: {path}: a secret was removed from the stored doc, line {lines}", file=sys.stderr)
        if as_json:
            print(k.dumps(results))
        return 2 if failed else 0
    elif a.doc_cmd == "export":
        written, unchanged, skipped = docfiles.export(k, a.folder, board, a.force)
        for path in skipped:
            print(f"skipped {path}: it differs from the board (push it first, or --force)", file=sys.stderr)
        if as_json:
            print(k.dumps({"written": written, "unchanged": unchanged, "skipped": skipped}))
        else:
            print(f"{len(written)} written, {len(unchanged)} unchanged, {len(skipped)} skipped")
        return 2 if skipped else 0
    elif a.doc_cmd == "history":
        out = k.list_revisions(a.slug, board=board)
        if as_json:
            print(k.dumps(out))
            return 0
        import time

        for r in out["revisions"]:
            day = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"]))
            who = r["agent"] + (f" ({r['user']})" if r["user"] else "")
            why = f": {r['summary']}" if r["summary"] else ""
            print(f"{r['rev']:>4}  {day}  {who}  {r['size']} B  {r['title']}{why}")
    elif a.doc_cmd == "delete":
        if not a.yes:
            raise ValueError(f"this removes {a.slug!r} and its whole history for good: repeat it with --yes")
        out = k.delete_doc(a.slug, board=board)
        print(k.dumps(out) if as_json else f"deleted {out['slug']} from board {out['board']}")
    return 0


def _offer_note(release, ids):
    """Adding an epic does not pull its children in: say which are left and how to add them."""
    listed = " ".join(f"#{i}" for i in ids)
    print(
        f"note: {len(ids)} open child task(s) of the epic are in no release: {listed}; "
        f"add them with: --release {release!r} --with-children (or release update --task)",
        file=sys.stderr,
    )


def _release_date(r):
    if not r["target_date"]:
        return "no date"
    if r["status"] in ("released", "cancelled"):
        return r["target_date"]
    days = r["days_left"]
    left = "today" if days == 0 else f"in {days}d" if days > 0 else f"{-days}d ago"
    return f"{r['target_date']} ({left})"


def _release_line(r):
    extra = "".join(
        [
            " LATE" if r["late"] else "",
            f", {r['blocked']} blocked" if r["blocked"] else "",
            f", {r['decisions']} decision(s)" if r["decisions"] else "",
        ]
    )
    done = f"{r['progress']['done']}/{r['progress']['total']} done"
    return f"{r['name']}  [{r['status']}]  {_release_date(r)}  {done}{extra}"


def _release(a, k, board, as_json):
    """`agent-kanban release ...`."""
    if a.release_cmd == "list":
        out = k.list_releases(board=board, status=a.status)
        if as_json:
            print(k.dumps(out))
            return
        star = board == "*" or os.environ.get("KANBAN_BOARD") == "*"
        for r in out["releases"]:
            print((f"[{r['board']}] " if star else "") + _release_line(r))
        print(f"{len(out['releases'])} release(s)")
    elif a.release_cmd == "show":
        r = k.get_release(a.name, board=board)
        if as_json:
            print(k.dumps(r))
            return
        print(_release_line(r))
        if r["goal"]:
            print(r["goal"])
        if r["doc"]:
            print(f"doc: {r['doc']}")
        if r["counts"]:
            print(", ".join(f"{s}: {n}" for s, n in sorted(r["counts"].items())))
        done = [c for c in r["cards"] if c["status"] in ("done", "cancelled")]
        blocked = [c for c in r["cards"] if c["status"] == "blocked"]
        other = [c for c in r["cards"] if c not in done and c not in blocked]
        for title, cards in (("blocked", blocked), ("open", other), ("done", done)):
            if cards:
                print(f"{title}:")
            for c in cards:
                why = f": {c['blocker_kind']}" if c.get("blocker_kind") else ""
                waits = c.get("waits_for")
                outside = "  waits outside the release for " + " ".join(f"#{i}" for i in waits) if waits else ""
                print(f"  #{c['id']:<4} [{c['status']}{why}] {c['title']}{outside}")
    else:
        agent = a.agent
        if not agent:
            from agent_kanban.client import worktree

            agent = (worktree.find_binding(os.getcwd()) or {}).get("agent") or "MAIN"
        fields = {
            "name": getattr(a, "new_name", None),
            "start_date": a.start,
            "target_date": a.date,
            "status": a.status,
            "goal": a.goal,
            "doc": a.doc,
            "tasks": a.task,
            "remove_tasks": getattr(a, "remove_task", None),
        }
        out = k.write_release(
            a.name,
            agent,
            board=board,
            op_id=a.op_id,
            create=a.release_cmd == "add",
            with_children=a.with_children,
            force=a.force,
            **{key: value for key, value in fields.items() if value is not None},
        )
        if as_json:
            print(k.dumps(out))
        else:
            print(f"{'created' if out['created'] else 'updated'} release {out['release']} [{out['status']}]")
        if out.get("release_offer"):
            _offer_note(out["release"], out["release_offer"])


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


BROKEN_PIPE_EXIT = 141  # 128 + SIGPIPE: what a shell reports for any tool whose reader went away


def _drop_stdout():
    """Point stdout at /dev/null, so the interpreter's own flush at exit has nothing left to complain about."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv=None):
    """_main, ending quietly when the reader of our output went away (`agent-kanban list | head`). Short output is
    still buffered when _main returns, so it is flushed here, where that can be caught. A connection to the
    server or the database that breaks never gets here as BrokenPipeError: its client wraps it."""
    try:
        out = _main(argv)
        if sys.stdout is not None:
            sys.stdout.flush()
        return out
    except BrokenPipeError:
        _drop_stdout()
        sys.exit(BROKEN_PIPE_EXIT)
    except SystemExit:  # an exit code of its own (an error, --help) stays what it is
        try:
            if sys.stdout is not None:
                sys.stdout.flush()
        except BrokenPipeError:
            _drop_stdout()
        raise


def _main(argv=None):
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
    _normalize(a)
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
    # `release` goes on the wire only when the user gave it: an older server refuses an argument it does not know.
    release = getattr(a, "release", None)
    release_kw = {} if release is None else {"release": release}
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
            # Same rule as kanban_list: a compact list is capped at one page, and only says so (footer or
            # envelope) when more tasks match; one row more than the page shows that.
            paged = a.limit is not None or a.full or a.offset > 0
            eff_limit = a.limit if a.limit is not None else k.LIST_PAGE_DEFAULT
            rows = k.list_tasks(
                a.status,
                a.lane,
                a.assignee,
                a.all,
                board=board_arg,
                q=a.query or None,
                blocker_kind=a.blocker_kind,
                limit=eff_limit if paged else eff_limit + 1,
                offset=a.offset,
                **release_kw,
            )
            if not paged and len(rows) > eff_limit:
                rows, paged = rows[:eff_limit], True
            total = (
                k.count_tasks(
                    a.status,
                    a.lane,
                    a.assignee,
                    a.all,
                    board=board_arg,
                    q=a.query or None,
                    blocker_kind=a.blocker_kind,
                    **release_kw,
                )
                if paged
                else None
            )
            if as_json:
                items = rows if a.full else [k.compact_list_item(t) for t in rows]
                if a.full and not a.with_description:
                    items = k.preview_descriptions(items)
                fields = a.fields.split(",") if a.fields else None
                if fields:
                    items = k.project_fields(items, fields)
                if a.format == "table":  # one minified line: the point of the table is fewer tokens
                    import json

                    payload = k.list_table(items, a.full, fields)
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
                        + (f"  due {t['due_date']}" if t.get("due_date") else "")
                    )
                if paged:
                    print(f"showing {len(rows)} of {total} task(s); page with --offset {a.offset + len(rows)}")
                else:
                    print(f"{len(rows)} task(s)")
        elif a.cmd == "add":
            k.check_new_status(a.status, handing_out=True)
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
                **release_kw,
                **({} if a.due is None else {"due_date": a.due}),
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
            if a.clear_parent and a.parent is not None:
                raise ValueError("give --parent or --clear-parent, not both")
            # Only what the user set: a server that predates a field refuses the unknown argument.
            edits = {
                name: [i for value in given for i in value.split(",")]
                for name, given in (("add_depends_on", a.depends_on), ("remove_depends_on", a.remove_depends_on))
                if given
            }
            parent_id = 0 if a.clear_parent else a.parent
            for name, value in (
                ("title", a.title),
                ("description", a.desc),
                ("parent_id", parent_id),
                ("due_date", a.due),
            ):
                if value is not None:
                    edits[name] = value
            out = k.update(
                a.id,
                a.agent,
                a.status,
                a.note,
                a.mr,
                a.report,
                a.assignee,
                **edits,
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
                **release_kw,
                **({"with_children": True} if a.with_children else {}),
            )
            if wt_path:
                from agent_kanban.client import worktree as _wt

                _wt.bind(wt_path, a.agent, a.id, board=board_arg, core=k)
            print(k.dumps(out) if as_json else "ok")
            if out.get("release_offer"):
                _offer_note(out["release"], out["release_offer"])
        elif a.cmd == "move":
            out = k.update(a.id, a.agent, op_id=a.op_id, lane=a.lane)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "done":
            out = k.update(a.id, a.agent, "done", a.note, a.mr, a.report, op_id=a.op_id, link=a.link, force=a.force)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "block":
            if not a.blocker_kind and not a.force:
                raise ValueError(
                    "block needs --blocker-kind (decision, credential, external, upstream or infra), "
                    "or --force when urgent"
                )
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
                force=a.force,
            )
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "blocker-kind":
            out = k.set_blocker_kind(a.ids, a.agent, a.kind)
            if as_json:
                print(k.dumps(out))
            else:
                for f in out["failed"]:
                    print(f"#{f['id']}: {f['error']}", file=sys.stderr)
                print(f"{len(out['updated'])} updated, {len(out['failed'])} refused")
            if out["failed"]:
                sys.exit(1)
        elif a.cmd == "pause":
            out = k.pause(a.id, a.agent, a.until, a.note, op_id=a.op_id)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd == "hb":
            agent, task = a.agent, a.task
            if agent is None:
                from agent_kanban.client import worktree as _wt

                b = _wt.find_binding(os.getcwd())
                if not b:
                    raise ValueError("hb needs an agent, or run inside a worktree bound with `worktree bind`")
                agent, task = b["agent"], task if task is not None else b["task"]
            out = k.heartbeat(agent, task, a.note)
            print(k.dumps(out) if as_json else "ok")
        elif a.cmd in ("show", "get"):
            t = k.read_task(a.id, a.events_limit)
            print(k.dumps(t if a.full and not a.compact else k.compact(t)))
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
        elif a.cmd == "release":
            _release(a, k, board_arg, as_json)
        elif a.cmd == "doc":
            code = _doc(a, k, board_arg, as_json)
            if code:
                sys.exit(code)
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
        elif a.cmd == "repo":
            from agent_kanban.core import repos

            board = boards.resolve(board_arg)[0]
            if a.repo_cmd == "link":
                out = repos.link_repo(board, a.repo, a.provider)
                text = f"ok: {out['host']}/{out['path']} -> board {board}; links completed on {out['tasks_updated']} task(s)"
            elif a.repo_cmd == "unlink":
                out = repos.unlink_repo(board, a.repo, a.provider)
                text = "ok"
            else:
                out = repos.list_repos(board)
                text = "\n".join(f"{r['provider']} {r['host']}/{r['path']}" for r in out) or "no linked repository"
            print(k.dumps(out) if as_json else text)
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
    except BrokenPipeError:  # a ConnectionError, but of our own stdout: see main()
        raise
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

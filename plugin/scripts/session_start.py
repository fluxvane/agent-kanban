#!/usr/bin/env python3
"""Claude Code SessionStart hook for the agent-kanban plugin.

Prints one line of plain text — board, lanes, open-task count, and the board's event cursor with a
one-line polling hint — which Claude Code adds to the session's context (plain stdout on exit 0 is
injected for SessionStart hooks). Reads the hook's JSON input on stdin for `cwd`.

In remote mode (KANBAN_URL / [remote] url, see `agent-kanban login`) the CLI it calls talks to the hosted
server over HTTPS, so this hook needs no database driver either.

Never breaks the session: every failure is swallowed and the process exits 0.
Total time is capped by `hooks.timeout_secs` in hooks.json; the script keeps
its own tighter budget so both CLI calls finish well under it.

`AGENT_KANBAN_BIN` overrides the binary name (tests, custom installs).
"""

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

BUDGET = 2.5  # seconds for the whole script


def _run_cli(exe, argv, cwd, deadline):
    try:
        out = subprocess.run(
            [exe, *argv],
            capture_output=True,
            text=True,
            cwd=cwd or None,
            timeout=max(deadline - time.monotonic(), 0.1),
        )
    except (FileNotFoundError, NotADirectoryError):
        # the reported cwd is gone; board resolution falls back to our cwd
        out = subprocess.run(
            [exe, *argv],
            capture_output=True,
            text=True,
            timeout=max(deadline - time.monotonic(), 0.1),
        )
    if out.returncode != 0:
        return None
    return json.loads(out.stdout)


def _context(exe, cwd, deadline):
    """`agent-kanban context --json` as a dict, or None on any failure."""
    try:
        data = _run_cli(exe, ["context", "--json"], cwd, deadline)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _open_count(exe, cwd, deadline):
    """Number of open tasks on the resolved board, or None on any failure."""
    try:
        rows = _run_cli(exe, ["list", "--json"], cwd, deadline)
        if isinstance(rows, dict):  # more than one page: {tasks,total,limit,offset}
            total = rows.get("total")
            return total if isinstance(total, int) and not isinstance(total, bool) else None
        return len(rows) if isinstance(rows, list) else None
    except Exception:
        return None


def build_context(stdin_text, now=None):
    """The context line to inject, or '' when the board can't be reached."""
    try:
        data = json.loads(stdin_text or "{}")
    except ValueError:
        data = {}
    cwd = data.get("cwd") if isinstance(data, dict) else None
    exe = os.environ.get("AGENT_KANBAN_BIN") or shutil.which("agent-kanban")
    if not exe:
        return ""
    deadline = (now or time.monotonic()) + BUDGET
    # Two independent CLI calls (each one DB session, or one HTTP request in remote mode): run them
    # side by side so the hook costs the slower of the two, not their sum.
    with ThreadPoolExecutor(max_workers=2) as pool:
        ctx_job = pool.submit(_context, exe, cwd, deadline)
        count_job = pool.submit(_open_count, exe, cwd, deadline)
        ctx, n = ctx_job.result(), count_job.result()
    if not ctx:
        return ""
    open_txt = str(n) if n is not None else "unknown"
    lanes = ", ".join(str(x) for x in ctx.get("lanes") or [])
    line = f"agent-kanban board '{ctx.get('board', '?')}' (lanes: {lanes}): {open_txt} open tasks"
    cursor = ctx.get("event_cursor")
    if isinstance(cursor, int) and not isinstance(cursor, bool):
        line += f"; cursor={cursor}; poll cheaply: kanban_list since={cursor} include_closed=true"
    return line


def main():
    text = build_context(sys.stdin.read())
    if text:
        print(text)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # a hook must never break the session
    sys.exit(0)

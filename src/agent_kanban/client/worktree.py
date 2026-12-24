"""Bind a working directory (usually a git worktree) to an agent and a task.

The binding lives in `<dir>/.agent-kanban.toml`:

    board = "default"   # optional, same key board resolution already reads
    agent = "W97"
    task = 42

Hooks (`agent-kanban hook …`) look for the nearest file with an `agent` key to
know who is working on what. This module must stay cheap to import: the
post-tool-use hook runs on every tool call of every Claude session, and it
returns before core is imported when no binding exists.
"""

import os
import re
import tomllib

FILENAME = ".agent-kanban.toml"
_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _read(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError):
        return None


def find_binding(cwd=None):
    """Nearest `.agent-kanban.toml` (walking up from cwd) that names an agent.
    Returns {"agent", "task", "path"} or None. Files without `agent` (e.g. a
    workspace-root file that only sets `board`) are skipped."""
    d = os.path.abspath(cwd or os.getcwd())
    while True:
        p = os.path.join(d, FILENAME)
        data = _read(p) if os.path.isfile(p) else None
        if data and data.get("agent"):
            task = data.get("task")
            try:
                task = int(task) if task is not None else None
            except (TypeError, ValueError):
                task = None
            return {"agent": str(data["agent"]), "task": task, "path": p}
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _render(data):
    lines = [
        "# agent-kanban binding for this directory (written by `agent-kanban worktree bind`).",
        "# Hooks use agent/task to heartbeat and attach MRs automatically.",
    ]
    for key in ("board", "agent"):
        if data.get(key):
            lines.append(f'{key} = "{data[key]}"')
    if data.get("task") is not None:
        lines.append(f"task = {int(data['task'])}")
    return "\n".join(lines) + "\n"


def _git_exclude(path):
    """Add FILENAME to the repo's info/exclude (shared by all worktrees) so it
    never ends up in a commit. Silently skipped outside git."""
    import subprocess  # only `worktree bind` needs it; keep it off the hook path

    try:
        common = subprocess.run(
            ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if common.returncode != 0:
        return None
    exclude = os.path.join(common.stdout.strip(), "info", "exclude")
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    try:
        with open(exclude) as f:
            existing = f.read()
    except FileNotFoundError:
        existing = ""
    if FILENAME not in {ln.strip() for ln in existing.splitlines()}:
        with open(exclude, "a") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(FILENAME + "\n")
    return exclude


def bind(path, agent, task, board=None, core=None):
    """Write agent/task (and optionally board) into <path>/.agent-kanban.toml,
    keeping an existing board key. The task must exist (checked on `core`: the database,
    or the remote client in remote mode)."""
    if not os.path.isdir(path):
        raise ValueError(f"not a directory: {path}")
    if not _AGENT_RE.match(agent or ""):
        raise ValueError(f"invalid agent name {agent!r}")
    task = int(task)
    if core is None:
        from agent_kanban import core

    found = core.get_task(task)
    if found is None or found.get("archived"):  # a server answers an archived task too: nothing to work on
        raise ValueError(f"task {task} not found")
    p = os.path.join(path, FILENAME)
    data = _read(p) or {}
    data.update({"agent": agent, "task": task})
    if board:
        data["board"] = board
    with open(p, "w") as f:
        f.write(_render(data))
    return {"path": p, "agent": agent, "task": task, "board": data.get("board"), "git_exclude": _git_exclude(path)}


def _git(cwd, *args):
    """Run git in `cwd`; the CompletedProcess on success, None outside a repo or on any failure."""
    import subprocess  # only the worktree commands need it; keep it off the hook path

    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r if r.returncode == 0 else None


def worktree_roots(cwd=None):
    """Every worktree root of the repo containing cwd (the main one first); [] outside git."""
    r = _git(cwd or os.getcwd(), "worktree", "list", "--porcelain")
    if r is None:
        return []
    return [ln[len("worktree ") :] for ln in r.stdout.splitlines() if ln.startswith("worktree ")]


def scan_bindings(cwd=None):
    """The bindings written in this repo's worktrees: [{agent, task, path}] from .agent-kanban.toml
    files. The local half of `worktree show`: the other half is the board's own record."""
    out = []
    for root in worktree_roots(cwd):
        data = _read(os.path.join(root, FILENAME))
        if data and data.get("agent"):
            try:
                task = int(data["task"]) if data.get("task") is not None else None
            except (TypeError, ValueError):
                task = None
            out.append({"agent": str(data["agent"]), "task": task, "path": root})
    return out


def is_clean(path):
    """True when the worktree at `path` has no uncommitted or untracked changes."""
    r = _git(path, "status", "--porcelain")
    return r is not None and not r.stdout.strip()


def default_target(path):
    """The branch worktrees of this repo merge into: origin/HEAD when set, else main, else master."""
    r = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r and r.stdout.strip():
        return r.stdout.strip()
    for cand in ("main", "master"):
        if _git(path, "rev-parse", "--verify", "-q", f"refs/heads/{cand}") is not None:
            return cand
    return None


def is_merged(path, target):
    """True when HEAD of the worktree at `path` is already contained in `target`."""
    return target is not None and _git(path, "merge-base", "--is-ancestor", "HEAD", target) is not None


def unbind(path):
    """Drop agent/task from <path>/.agent-kanban.toml; delete the file if nothing is left."""
    p = os.path.join(path, FILENAME)
    data = _read(p)
    if data is None:
        return {"path": p, "removed": False}
    data.pop("agent", None)
    data.pop("task", None)
    if data.get("board"):
        with open(p, "w") as f:
            f.write(_render(data))
    else:
        os.remove(p)
    return {"path": p, "removed": True}


def remove_worktree(main, path):
    """Remove a linked worktree (run from the main worktree). True when git did it."""
    return _git(main, "worktree", "remove", path) is not None

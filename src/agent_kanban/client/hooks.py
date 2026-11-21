"""Claude Code hooks: keep the board current without relying on the agent to remember.

Installed at user level (`agent-kanban hooks install`), so they run in every
Claude session; they only act when the session's cwd sits under a
`.agent-kanban.toml` that names an agent and a task (see worktree.py).

- post-tool-use: heartbeat the bound task at most once per
  `hooks.heartbeat_secs` (default 300), and attach MR/PR URLs printed by
  `glab mr create`, `gh pr create` or `git push`.
- session-end: note on the task that the session ended.

Hooks never mark a task done or change its status: finishing is a judgement
call the agent makes. A hook must never break the tool call, so every error is
swallowed (and logged to <home>/hook.log) and the process always exits 0.
"""

import json
import os
import re
import time

from agent_kanban import config
from agent_kanban.client.worktree import find_binding

MARKER = "agent-kanban hook"  # identifies our entries in settings.json
# The flag every command we install carries: it marks the entry whatever the program is
# called, so install stays idempotent and uninstall finds ours.
MARKER_FLAG = "--agent-kanban-hook"
# How our entries look in settings.json. The program is spelled with a dash when it is on
# PATH ("agent-kanban hook") and with an underscore when it runs as a module
# ("python -m agent_kanban hook"), and it may sit behind any wrapper path: match the shape
# of the invocation, not one spelling, or install writes a second group every time and
# uninstall never removes ours. Add a new spelling here when the program is renamed.
MARKER_RES = (
    re.compile(re.escape(MARKER_FLAG)),
    re.compile(r"agent[-_]kanban\b[\s_-]*hook\b"),
)
_MR_CMD = re.compile(r"\b(glab\s+mr\s+(create|update)|gh\s+pr\s+create|git\s+push)\b")
_MR_URL = re.compile(
    r"https://[^\s\"'<>\\]+/-/merge_requests/\d+"
    r"|https://github\.com/[^\s\"'<>\\/]+/[^\s\"'<>\\/]+/pull/\d+"
)


def _log(msg):
    try:
        os.makedirs(config.home(), exist_ok=True)
        with open(os.path.join(config.home(), "hook.log"), "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg[:500] + "\n")
    except OSError:
        pass


def _state_path(agent, task):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{agent}-{task}")
    return os.path.join(config.home(), "hook-state", safe + ".json")


def _due(agent, task, now, interval):
    p = _state_path(agent, task)
    try:
        with open(p) as f:
            last = json.load(f).get("last_heartbeat", 0)
    except (OSError, ValueError):
        last = 0
    return now - last >= interval


def _mark(agent, task, now):
    p = _state_path(agent, task)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump({"last_heartbeat": now}, f)


def mr_urls(tool_input, tool_response):
    """MR/PR URLs from a Bash call that created or pushed one; [] otherwise."""
    cmd = (tool_input or {}).get("command") or ""
    if not _MR_CMD.search(cmd):
        return []
    text = tool_response if isinstance(tool_response, str) else json.dumps(tool_response or {})
    seen = []
    for u in _MR_URL.findall(text):
        u = u.rstrip(".,);")
        if u not in seen:
            seen.append(u)
    return seen


def _remote():
    """The remote client when KANBAN_URL / [remote] url is set, else None. One HTTP call per hook, inside
    the hook's own time budget (cli._hook gives up after hooks.timeout_secs)."""
    from agent_kanban.client import remote

    if not remote.configured():
        return None
    return remote.from_config(budget=max(config.setting("hooks", "timeout_secs", 3, cast=float) - 0.5, 0.5))


def _held(core, binding):
    """The bound task if it is still open and held by the bound agent, else None."""
    if binding["task"] is None:
        return None
    t = core.get_task(binding["task"], events_limit=1)
    if not t or t["status"] in ("done", "cancelled") or t["assignee"] != binding["agent"]:
        return None
    return t


def post_tool_use(data, now=None):
    now = now or time.time()
    binding = find_binding(data.get("cwd"))
    if not binding:
        return {"action": "noop", "reason": "no binding"}
    urls = mr_urls(data.get("tool_input"), data.get("tool_response")) if data.get("tool_name") == "Bash" else []
    interval = config.setting("hooks", "heartbeat_secs", 300)
    if not urls and not _due(binding["agent"], binding["task"], now, interval):
        return {"action": "noop", "reason": "throttled"}

    rc = _remote()  # only now: the no-op paths above stay cheap and never touch the network
    if rc is not None:
        agent, task = binding["agent"], binding["task"]
        if task is None:
            return {"action": "noop", "reason": "task not held by agent"}
        note = f"auto: active ({data.get('tool_name') or 'tool'})"
        out = rc.hook_touch(agent, task, urls, note, _due(agent, task, now, interval))
        if not out["held"]:
            return {"action": "noop", "reason": "task not held by agent"}
        if "heartbeat" in out["done"]:
            _mark(agent, task, now)
        return {"action": "+".join(out["done"]) or "noop", "task": task, "agent": agent, "mrs": urls}

    from agent_kanban import core

    if not _held(core, binding):
        return {"action": "noop", "reason": "task not held by agent"}
    agent, task = binding["agent"], binding["task"]
    done = []
    for u in urls:
        core.update(task, agent, mr=u)
        done.append("mr")
    if _due(agent, task, now, interval):
        core.heartbeat(agent, task, note=f"auto: active ({data.get('tool_name') or 'tool'})")
        _mark(agent, task, now)
        done.append("heartbeat")
    return {"action": "+".join(done) or "noop", "task": task, "agent": agent, "mrs": urls}


def session_end(data):
    binding = find_binding(data.get("cwd"))
    if not binding:
        return {"action": "noop", "reason": "no binding"}
    reason = data.get("reason") or "unknown"
    rc = _remote()
    if rc is not None:
        if binding["task"] is None or not rc.hook_session_end(binding["agent"], binding["task"], reason)["held"]:
            return {"action": "noop", "reason": "task not held by agent"}
        return {"action": "session_end", "task": binding["task"], "agent": binding["agent"]}
    from agent_kanban import core

    if not _held(core, binding):
        return {"action": "noop", "reason": "task not held by agent"}
    core.add_event(binding["task"], binding["agent"], "session_end", f"session ended ({reason})")
    return {"action": "session_end", "task": binding["task"], "agent": binding["agent"]}


EVENTS = {"post-tool-use": post_tool_use, "session-end": session_end}


def run(event, stdin_text):
    """Entry point for `agent-kanban hook <event>`. Never raises."""
    try:
        data = json.loads(stdin_text or "{}")
        if not isinstance(data, dict):
            return {"action": "noop", "reason": "bad input"}
        return EVENTS[event](data)
    except Exception as e:  # a hook must never break the session
        _log(f"{event}: {type(e).__name__}: {e}")
        return {"action": "error", "error": str(e)}


# ------------------------------------------------------------------ install into settings.json


def _entries(exe):
    """Our entries for a settings.json. The command carries MARKER_FLAG so the entry stays
    recognisable whatever the program is called from."""
    return {
        "PostToolUse": {
            "matcher": "*",
            "hooks": [{"type": "command", "command": f"{exe} hook post-tool-use {MARKER_FLAG}", "timeout": 5}],
        },
        "SessionEnd": {
            "hooks": [{"type": "command", "command": f"{exe} hook session-end {MARKER_FLAG}", "timeout": 5}]
        },
    }


def _ours(group):
    """True when the group holds one of OUR hook commands. The program is spelled with a dash
    when it is on PATH and with an underscore when it runs as a module, so every spelling we
    may have written is matched here: matching one of them only made install append a second
    group and left uninstall blind to ours."""
    for h in group.get("hooks", []):
        if not isinstance(h, dict):
            continue
        cmd = h.get("command") or ""
        if any(r.search(cmd) for r in MARKER_RES):
            return True
    return False


def install(settings_path, exe, dry_run=False):
    """Add our PostToolUse/SessionEnd entries to a Claude settings.json, replacing
    any previous agent-kanban entries and leaving every other hook untouched.
    Writes a timestamped backup first. Returns the new settings dict."""
    try:
        with open(settings_path) as f:
            settings = json.load(f)
    except FileNotFoundError:
        settings = {}
    if not isinstance(settings, dict):
        raise ValueError(f"{settings_path} is not a JSON object")
    hooks = settings.setdefault("hooks", {})
    for event, entry in _entries(exe).items():
        groups = [g for g in hooks.get(event, []) if not (isinstance(g, dict) and _ours(g))]
        groups.append(entry)
        hooks[event] = groups
    if not dry_run:
        _write_with_backup(settings_path, settings)
    return settings


def uninstall(settings_path, dry_run=False):
    """Remove our entries from a Claude settings.json, leaving every other hook untouched.
    A missing settings.json means there is nothing of ours to remove: it is not an error."""
    try:
        with open(settings_path) as f:
            settings = json.load(f)
    except FileNotFoundError:
        return {"hooks": {}}
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        kept = [g for g in hooks[event] if not (isinstance(g, dict) and _ours(g))]
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not dry_run:
        _write_with_backup(settings_path, settings)
    return settings


def _write_with_backup(path, settings):
    if os.path.exists(path):
        backup = f"{path}.bak-agent-kanban-{time.strftime('%Y%m%d-%H%M%S')}"
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp-agent-kanban"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)

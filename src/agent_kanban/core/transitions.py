"""State machine and role rules for task updates.

Roles: orchestrator (e.g. MAIN) and owner (e.g. OWNER, the human via web) are
privileged — they may do any transition. Workers may only touch their own tasks
and only via WORKER_TRANSITIONS. `paused` is never reachable through update();
pause() is the only way in, so a pause always carries an `until`.

`backlog` is planning, not work: it is in no worker transition, so only a
privileged role parks a task there or promotes it to `todo`.

`human` is the hand-over to a person: the agent says in the note what it needs. The
person answers by moving the task to `todo`, or the agent takes it back when it got the
answer elsewhere (in its own chat). Finishing it from there is the person's call.

Role name lists come from config (`roles.orchestrator` / `roles.owner` in
config.toml). A configured list fully replaces the default.
"""

from agent_kanban import config

ORCHESTRATOR, OWNER, WORKER = "orchestrator", "owner", "worker"
PRIVILEGED = frozenset({ORCHESTRATOR, OWNER})
LEASED = ("claimed", "in_progress", "waiting_ci")
# Statuses nobody holds: entering one clears the assignee.
UNHELD = ("backlog", "todo")


def _names(v):
    if isinstance(v, str):
        v = [v]
    return {str(x).strip().lower() for x in v}


def role_of(agent: str) -> str:
    name = (agent or "").strip().lower()
    orchestrators = _names(config.setting("roles", "orchestrator", ["MAIN"], cast=None))
    owners = _names(config.setting("roles", "owner", ["OWNER"], cast=None))
    if name in orchestrators:
        return ORCHESTRATOR
    if name in owners:
        return OWNER
    return WORKER


WORKER_TRANSITIONS = {
    "claimed": {"in_progress", "review", "human", "blocked", "done", "todo", "waiting_ci"},
    "in_progress": {"review", "human", "blocked", "done", "todo", "waiting_ci"},
    "waiting_ci": {"in_progress", "review", "human", "blocked", "done", "todo"},
    "review": {"in_progress", "done", "human", "blocked"},
    "human": {"in_progress", "todo"},
    "blocked": {"in_progress", "todo", "human"},
}


def check_update(
    task: dict, agent: str, *, status=None, assignee=None, lane=None, other_fields=False, role=None
) -> None:
    """Raise ValueError when not allowed. other_fields=True when mr/report/title/description/priority are set.
    `role` overrides the name-based role (authz.role_for: a principal decides it, not the agent label)."""
    tid = task["id"]
    if status == "paused":
        raise ValueError("use pause (with until) to pause a task")
    if (role or role_of(agent)) in PRIVILEGED:
        return
    if lane is not None and lane != task["lane"]:
        raise ValueError(f"task {tid}: only MAIN or OWNER can move a task to another lane")
    # worker rules, in order
    if status is None and assignee is None and not other_fields:
        return  # note-only updates are allowed on any task
    if task["assignee"] != agent:
        raise ValueError(
            f"task {tid}: {agent} is not the assignee ({task['assignee'] or 'unassigned'}); "
            "only the assignee, MAIN or OWNER can change it"
        )
    if assignee is not None and assignee != task["assignee"]:
        raise ValueError(f"task {tid}: only MAIN or OWNER can reassign a task")
    old = task["status"]
    if status is not None and status != old and status not in WORKER_TRANSITIONS.get(old, set()):
        raise ValueError(f"task {tid}: transition {old} -> {status} not allowed for role worker")

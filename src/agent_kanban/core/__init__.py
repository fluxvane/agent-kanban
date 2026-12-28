"""Tiny kanban for MAIN + worker agents on PostgreSQL (KANBAN_DATABASE_URL; see db.py).

Statuses: todo -> claimed -> in_progress -> review -> done | blocked | cancelled
          claimed/in_progress can also go to paused (quota backoff) -> todo.
          backlog (before todo) parks planned work: it is never handed out by claim
          and stays out of the default list until someone promotes it to todo.

Leases and lifecycle:
- Leases: claim() sets lease_expires_at; heartbeat/update by the assignee extends it.
  The reaper stamps tasks whose lease expired (a throttled lazy check at the start of
  core calls, plus the web server's background loop and the explicit reap()); the
  assignee is kept and the task shows as stale. review/blocked/done are never reaped.
- Pause: status 'paused' + paused_until + resume_hint, for 429/quota backoff. The
  reaper moves paused tasks back to todo when paused_until passes.
- Secret redaction: note/report/title/description are scrubbed before storing.
- Idempotency: optional op_id on add/update/claim/pause; a repeat returns the
  original result without a second effect (table `ops`, 24h TTL).

Boards and presence:
- Boards: every task belongs to a board (tasks.board, default 'default'). Board
  resolution lives in boards.py; add/list/claim take an optional board=.
- Presence: agents heartbeat into `presence` keyed by (board, name).

PostgreSQL only. Every hot path is a few pipelined batches (see db.Session): a
claim is 2 round trips, an update 2, a heartbeat 1, a get_task 1.
"""

# The package is the public surface (`from agent_kanban import core as k`); the code lives in the submodules:
# _base (shared), reaper (+ the session), ops (op_id), presence, tasks, claims, views.
# Test seams: tests patch _now, _touch_stmts, _reap_at and REAP_THROTTLE_SECS on this package. Submodules call
# them as `_k.<name>` through the package, never as an imported name, so one patch reaches every caller.
from agent_kanban.core._base import (  # noqa: F401
    ACTIVE,
    BLOCKER_KINDS,
    DESCRIPTION_PREVIEW_CHARS,
    LEASE_SECS_DEFAULT,
    LIST_PAGE_DEFAULT,
    LIST_PAGE_MAX,
    OPEN,
    OPS_TTL_SECS,
    STALE_SECS,
    STATUSES,
    WAITING_LEASE_SECS_DEFAULT,
    _agent_role,
    _event,
    _event_stmt,
    _like_esc,
    _norm_task_ids,
    _now,
    _parse_until,
    _priority,
    _role,
    _row,
    _stale,
    dumps,
)
from agent_kanban.core.claims import (  # noqa: F401
    _BOARD_LOCK,
    _DEP_GUARD,
    _OVERLAP_STATUSES,
    _WIP_GUARD,
    _claim_finish,
    _overlap_stmt,
    _overlaps_from,
    _validate_paths,
    claim,
    pause,
    set_blocker_kind,
    update,
)
from agent_kanban.core.docs import (  # noqa: F401
    DOC_KINDS,
    DOC_STATUSES,
    delete_doc,
    get_doc,
    list_docs,
    list_revisions,
    write_doc,
)
from agent_kanban.core.hierarchy import TYPES  # noqa: F401  (re-export)
from agent_kanban.core.ops import (  # noqa: F401
    _op_replay,
    _op_stmts,
    _scope_op,
    _store_op_stmts,
)
from agent_kanban.core.presence import (  # noqa: F401
    _TOUCH_CONFLICT,
    _TOUCH_SQL,
    IDLE_SECS,
    _task_probe,
    _touch_agent,
    _touch_stmts,
    add_event,
    agent_is_idle,
    agents,
    compact_agent,
    heartbeat,
)
from agent_kanban.core.reaper import (  # noqa: F401
    _REAP_EXPIRED,
    _REAP_PAUSED,
    REAP_THROTTLE_SECS,
    _maybe_reap,
    _reap_at,
    _reap_state,
    _session,
    conn,
    reap,
)
from agent_kanban.core.redact import _SECRET_PATTERNS, redact  # noqa: F401  (re-export)
from agent_kanban.core.releases import (  # noqa: F401
    RELEASE_STATUSES,
    get_release,
    list_releases,
    write_release,
)
from agent_kanban.core.roadmap import roadmap_plan  # noqa: F401
from agent_kanban.core.tasks import (  # noqa: F401
    _TABLE_OPTIONAL,
    HYDRATE_STMTS,
    NEW_STATUSES,
    TASK_STMTS,
    _apply_mr_state,
    _docs_from,
    _docs_stmt,
    _get_task,
    _hydrate,
    _hydrate_stmts,
    _Hydration,
    _progress,
    _task_filter,
    _task_from,
    _task_stmts,
    add_task,
    check_new_status,
    compact,
    compact_list_item,
    count_tasks,
    get_task,
    last_event_id,
    list_table,
    list_tasks,
    mr_links_for_sync,
    preview_descriptions,
    project_fields,
    read_task,
    set_mr_state,
    sync_mr_state,
    task_board,
    worktree_bindings,
)
from agent_kanban.core.views import (  # noqa: F401
    _board_tasks_capped,
    board,
    board_view,
    context,
    needs_me,
)
from agent_kanban.storage.db import LATEST_SCHEMA, MIGRATIONS  # noqa: F401  (re-export)

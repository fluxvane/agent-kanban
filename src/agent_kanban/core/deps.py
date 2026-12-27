"""The shape of the task graph on an existing task: adding and removing dependencies, refusing circles."""

from agent_kanban.core._base import _norm_task_ids

# Every change to the graph of an existing task takes this transaction lock before it reads, so two writers cannot
# each pass a check that their combined writes break (A waits for B while B starts to wait for A). Board names
# cannot contain ':', so it never collides with a board lock.
GRAPH_LOCK = ("SELECT pg_advisory_xact_lock(hashtextextended('agent-kanban:graph', 0))", None)


def id_list(value, name):
    """The unique task ids of an `add_depends_on` / `remove_depends_on` argument ([] when unset)."""
    if value is not None and not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of task ids")
    return _norm_task_ids(value)


def edges_stmt(dep_ids):
    """Every dependency edge reachable from `dep_ids`: what find_circle walks."""
    return (
        "WITH RECURSIVE r(id) AS (SELECT unnest(%s::bigint[]) UNION "
        "SELECT d.depends_on FROM task_deps d JOIN r ON d.task_id = r.id) "
        "SELECT d.task_id, d.depends_on FROM task_deps d JOIN r ON d.task_id = r.id ORDER BY d.task_id, d.depends_on",
        (dep_ids,),
    )


def find_circle(task_id, dep_ids, edges):
    """The shortest circle that "task_id depends on dep_ids" would close, as [task_id, ..., task_id], or None.
    `edges` are the rows of edges_stmt(dep_ids)."""
    graph = {}
    for r in edges:
        graph.setdefault(r["task_id"], []).append(r["depends_on"])
    came_from = dict.fromkeys(dep_ids)  # node -> the node it was reached from; None: a new dependency
    queue = list(dep_ids)
    for node in queue:  # breadth first: the list grows while it is walked
        if node == task_id:
            path = []
            while node is not None:
                path.append(node)
                node = came_from[node]
            return [task_id, *reversed(path)]
        for nxt in graph.get(node, ()):
            if nxt not in came_from:
                came_from[nxt] = node
                queue.append(nxt)
    return None


def circle_error(c, path, ref_filter, ref_args):
    """The refusal naming the circle. A task on it that the caller cannot see is not named."""
    cur = c.execute(f"SELECT id FROM tasks WHERE id = ANY(%s::bigint[]){ref_filter}", (path, *ref_args))
    seen = {r["id"] for r in cur}
    chain = " -> ".join(f"#{i}" if i in seen else "(hidden task)" for i in path)
    return ValueError(f"circular dependency: {chain} (each task waits for the next one)")

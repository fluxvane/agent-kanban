"""Issue types and the three-level hierarchy: epic > story/task/bug > subtask.

- An epic has no parent; its children are stories, tasks or bugs.
- A story, task or bug sits at the top or under an epic; its children are subtasks.
- A subtask always has a parent (a story, task or bug) and never has children.

Pure functions over type names: callers load the parent and children types and pass them in.
"""

TYPES = ("epic", "story", "task", "bug", "subtask")
DEFAULT_TYPE = "task"
_MID = ("story", "task", "bug")


def _check_known(t):
    if t not in TYPES:
        raise ValueError(f"bad type {t!r}; one of {', '.join(TYPES)}")


def infer_type(parent_type):
    """The type a new task gets when the caller names none: callers that predate types keep working."""
    if parent_type is None or parent_type == "epic":
        return DEFAULT_TYPE
    if parent_type in _MID:
        return "subtask"
    raise ValueError("epics cannot nest deeper than epic > task > subtask: a subtask cannot have children")


def check_parent(t, parent_type):
    """Raise ValueError unless a task of type `t` may sit under a parent of `parent_type` (None = top level)."""
    _check_known(t)
    if parent_type == "subtask":
        raise ValueError("epics cannot nest deeper than epic > task > subtask: a subtask cannot have children")
    if t == "epic":
        if parent_type is not None:
            raise ValueError("an epic cannot have a parent")
    elif t in _MID:
        if parent_type not in (None, "epic"):
            raise ValueError(f"a {t} can only sit under an epic (the parent is a {parent_type})")
    elif parent_type is None:
        raise ValueError("a subtask needs a parent (a story, task or bug)")
    elif parent_type not in _MID:
        raise ValueError(f"a subtask must sit under a story, task or bug (the parent is a {parent_type})")


def check_children(t, child_types):
    """Raise ValueError unless a task of type `t` may hold children of `child_types`."""
    _check_known(t)
    kinds = set(child_types)
    if not kinds:
        return
    if t == "subtask":
        raise ValueError("a subtask cannot have children")
    allowed = _MID if t == "epic" else ("subtask",)
    bad = sorted(kinds - set(allowed))
    if bad:
        noun = "an epic" if t == "epic" else f"a {t}"
        raise ValueError(f"children of {noun} must be {' or '.join(allowed)} (it has a {bad[0]})")


def resolve(t, parent_type):
    """The validated type of a new task: `t` when given, else inferred from the parent."""
    if t is None:
        return infer_type(parent_type)
    check_parent(t, parent_type)
    return t

"""Repositories linked to boards, and what is known about their merge requests.

A board links the repositories its tasks' MRs/PRs live in. That gives two things:
- Short refs (`be-app!12`, `widgets#7`) name a project only by the end of its path, which neither the GitLab API
  nor a webhook payload can be matched against. On a board that links the repository, the stored link gets its
  full `url` when it is attached (and existing links get it when the repository is linked), so everything that
  matches by URL works. An ambiguous short ref is refused, never guessed.
- `repo_mrs` keeps the last state a webhook reported per MR, whether or not a task links it yet, so an MR attached
  after its events were delivered shows its state at once.
"""

import json
import os
import re

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core.reaper import _session

PROVIDERS = ("gitlab", "github")
_KIND_PROVIDER = {"mr": "gitlab", "pr": "github"}
_MR_URL = re.compile(r"^https?://(?:[^/@]*@)?([^/]+)/(.+?)/(-/merge_requests|pull)/(\d+)(?:[/?#].*)?$", re.I)
_SHORT = re.compile(r"^([\w.-]+(?:/[\w.-]+)*)([!#])(\d+)$")
_REPO_URL = re.compile(r"^https?://(?:[^/@]*@)?([^/]+)/([^?#]+)", re.I)
_PATH = re.compile(r"^[\w.-]+(?:/[\w.-]+)+$")


def _host(host):
    return re.sub(r":(80|443)$", "", host.lower())


def parse_mr(ref):
    """(provider, host | None for a short ref, path, number) of an MR/PR ref or URL, else None."""
    ref = (ref or "").strip()
    m = _MR_URL.match(ref)
    if m:
        provider = "github" if m.group(3).lower() == "pull" else "gitlab"
        return provider, _host(m.group(1)), m.group(2), int(m.group(4))
    m = _SHORT.match(ref)
    if m:
        return ("gitlab" if m.group(2) == "!" else "github"), None, m.group(1), int(m.group(3))
    return None


def parse_repo(spec, provider=None):
    """(provider, host, path) of a repository URL or a full `group/project` path (GitLab unless told otherwise)."""
    if provider is not None and provider not in PROVIDERS:
        raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}")
    spec = (spec or "").strip()
    m = _REPO_URL.match(spec)
    host, path = (_host(m.group(1)), m.group(2)) if m else (None, spec)
    path = path.split("/-/")[0].strip("/").removesuffix(".git")
    if not _PATH.match(path):
        raise ValueError(f"not a repository: {spec!r} (give its URL or full path, e.g. acme/team/be-app)")
    if provider is None:
        provider = "github" if host == "github.com" else "gitlab"
    if host is None:
        host = "github.com" if provider == "github" else (os.environ.get("KANBAN_GITLAB_HOST") or "gitlab.com").lower()
    return provider, host, path


def for_task_stmt(task_id):
    """The repositories linked to the board of a task."""
    return (
        "SELECT r.id, r.provider, r.host, r.path FROM board_repos br JOIN repos r ON r.id = br.repo_id "
        "WHERE br.board = (SELECT board FROM tasks WHERE id=%s)",
        (task_id,),
    )


def locate(link, repos):
    """(repo, number) of the linked repository an mr/pr link points into, or None. Raises ValueError when a
    short ref fits more than one."""
    if link.get("kind") not in _KIND_PROVIDER:
        return None
    parsed = parse_mr(link.get("url") or link.get("ref"))
    if parsed is None:
        return None
    provider, host, path, number = parsed
    path = path.lower()
    same = [r for r in repos if r["provider"] == provider and host in (None, r["host"])]
    hits = [r for r in same if r["path"].lower() == path]
    if not hits and host is None:
        hits = [r for r in same if r["path"].lower().endswith("/" + path)]
    if len(hits) > 1:
        names = ", ".join(sorted(f"{r['host']}/{r['path']}" for r in hits))
        raise ValueError(f"{link['ref']!r} is ambiguous on this board ({names}): use the full path or the URL")
    return (hits[0], number) if hits else None


def mr_url(repo, number):
    page = "pull" if repo["provider"] == "github" else "-/merge_requests"
    return f"https://{repo['host']}/{repo['path']}/{page}/{number}"


def attach_stmts(task_id, link, repos):
    """Give `link` its URL when it points into a linked repository (in place), and return the statements that
    copy the MR state already known for it."""
    found = locate(link, repos)
    if found is None:
        return []
    repo, number = found
    link["url"] = link.get("url") or mr_url(repo, number)
    if link["kind"] != "mr":
        return []
    return [
        (
            "INSERT INTO mr_state(task_id, ref, state, pipeline_status, checked_at) "
            "SELECT %s, %s, state, pipeline_status, %s FROM repo_mrs WHERE repo_id=%s AND number=%s "
            "ON CONFLICT (task_id, ref) DO NOTHING",
            (task_id, link["ref"], _k._now(), repo["id"], number),
        )
    ]


def _complete_links(c, board):
    """Give the board's existing short refs their URL. Returns how many tasks changed. Refs that fit several
    repositories are left alone, and `updated_at` is not touched: nothing happened to the task itself."""
    repos = c.execute(
        "SELECT r.id, r.provider, r.host, r.path FROM board_repos br JOIN repos r ON r.id = br.repo_id "
        "WHERE br.board=%s",
        (board,),
    ).fetchall()
    rows = c.execute(
        "SELECT id, links FROM tasks WHERE board=%s AND links ~ %s ORDER BY id FOR UPDATE",
        (board, r'"url"\s*:\s*null'),
    ).fetchall()
    writes, changed = [], 0
    for row in rows:
        links, hit = json.loads(row["links"]), False
        for link in links:
            if link.get("url"):
                continue
            try:
                writes += attach_stmts(row["id"], link, repos)
            except ValueError:
                continue
            hit = hit or bool(link.get("url"))
        if hit:
            changed += 1
            writes.append(("UPDATE tasks SET links=%s WHERE id=%s", (json.dumps(links, ensure_ascii=False), row["id"])))
    if writes:
        c.batch(*writes)
    return changed


def link_repo(board, spec, provider=None):
    """Link a repository to a board and complete the short refs its tasks already have. Idempotent. SYSTEM only:
    nothing here proves that the caller has access to the repository."""
    authz.require_system("linking a repository")
    provider, host, path = parse_repo(spec, provider)
    boards.require_existing(board)
    with _session(write=True) as c:
        repo = c.execute(
            "INSERT INTO repos(provider, host, path, created_at) VALUES(%s,%s,%s,%s) "
            "ON CONFLICT (provider, host, lower(path)) DO UPDATE SET path=excluded.path "
            "RETURNING id, provider, host, path",
            (provider, host, path, _k._now()),
        ).fetchone()
        c.execute(
            "INSERT INTO board_repos(board, repo_id, created_at) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (board, repo["id"], _k._now()),
        )
        return {**dict(repo), "board": board, "tasks_updated": _complete_links(c, board)}


def unlink_repo(board, spec, provider=None):
    """Remove a repository from a board; one no board links any more is forgotten with its MR states."""
    authz.require_system("unlinking a repository")
    provider, host, path = parse_repo(spec, provider)
    boards.require_existing(board)
    with _session(write=True) as c:
        n = c.execute(
            "DELETE FROM board_repos br USING repos r WHERE r.id = br.repo_id AND br.board=%s AND r.provider=%s "
            "AND r.host=%s AND lower(r.path)=lower(%s)",
            (board, provider, host, path),
        ).rowcount
        if not n:
            raise ValueError(f"{host}/{path} is not linked to board {board!r}")
        c.execute(boards.FORGET_UNLINKED_REPOS)
    return {"ok": True}


def list_repos(board):
    """The repositories linked to a board."""
    boards.require_existing(board, "read")
    with _session(write=False) as c:
        rows = c.execute(
            "SELECT r.id, r.provider, r.host, r.path FROM board_repos br JOIN repos r ON r.id = br.repo_id "
            "WHERE br.board=%s ORDER BY r.host, r.path",
            (board,),
            last=True,
        )
        return [dict(r) for r in rows]


def record_mr(url, state="", state_at=None, pipeline_status="", pipeline_id=None):
    """Remember what a webhook said about an MR of a linked repository. Deliveries can arrive out of order: a
    state older than the stored one (`state_at`) or a pipeline older than the stored one (`pipeline_id`) is
    dropped, and '' means "not told". Returns the resulting {state, pipeline_status}, or None when no board links
    the repository. SYSTEM only."""
    authz.require_system("record_mr")
    parsed = parse_mr(url)
    if parsed is None or parsed[1] is None:
        return None
    provider, host, path, number = parsed
    with _session(write=True) as c:
        row = c.execute(
            "INSERT INTO repo_mrs AS m (repo_id, number, state, state_at, pipeline_status, pipeline_id, updated_at) "
            "SELECT id, %s, %s, %s::float8, %s, %s::bigint, %s FROM repos "
            "WHERE provider=%s AND host=%s AND lower(path)=lower(%s) "
            "ON CONFLICT (repo_id, number) DO UPDATE SET "
            "state = CASE WHEN excluded.state = '' OR excluded.state_at < m.state_at THEN m.state "
            "ELSE excluded.state END, "
            "state_at = GREATEST(m.state_at, excluded.state_at), "
            "pipeline_status = CASE WHEN excluded.pipeline_status = '' OR excluded.pipeline_id < m.pipeline_id "
            "THEN m.pipeline_status ELSE excluded.pipeline_status END, "
            "pipeline_id = GREATEST(m.pipeline_id, excluded.pipeline_id), updated_at = excluded.updated_at "
            "RETURNING state, pipeline_status",
            (number, state, state_at, pipeline_status, pipeline_id, _k._now(), provider, host, path),
            last=True,
        ).fetchone()
    return dict(row) if row else None

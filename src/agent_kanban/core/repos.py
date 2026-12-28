"""Repositories linked to boards, and what is known about their merge requests.

A board links the repositories its tasks' MRs/PRs live in. That gives two things:
- Short refs (`be-app!12`, `widgets#7`) name a project only by the end of its path, which neither the GitLab API
  nor a webhook payload can be matched against. On a board that links the repository, the stored link gets its
  full `url` when it is attached (and existing links get it when the repository is linked), so everything that
  matches by URL works. An ambiguous short ref is refused, never guessed.
- `repo_mrs` keeps the last state a webhook reported per MR, whether or not a task links it yet, so an MR attached
  after its events were delivered shows its state at once.

A repository is found by (provider, host, path). One connected from the board page also has the provider's own id
(`external_id`), which a rename or transfer does not change: match_event() follows the new path with it.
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
RENAME_SLACK_SECS = 60  # how far the provider's clock may be behind ours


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


def web_url(repo):
    return f"https://{repo['host']}/{repo['path']}"


# ---- one repository, one row -------------------------------------------------------------------


def _find(c, provider, host, path, external_id):
    """(the row at `path` | None, [the rows with the provider's id]), locked."""
    rows = c.execute(
        "SELECT id, provider, host, path, external_id, hook_uid, last_event_at FROM repos "
        "WHERE provider=%s AND host=%s AND (lower(path)=lower(%s) OR (external_id <> '' AND external_id=%s)) "
        "ORDER BY id FOR NO KEY UPDATE",
        (provider, host, path, external_id),
    ).fetchall()
    holder = next((r for r in rows if r["path"].lower() == path.lower()), None)
    return holder, [r for r in rows if external_id and r["external_id"] == external_id]


def _absorb(c, repo, others):
    """Merge rows of the same repository into `repo`: their boards and what is known about their MRs."""
    for other in others:
        ids = (repo["id"], other["id"])
        c.batch(
            (
                "INSERT INTO board_repos AS br (board, repo_id, created_at, auto_close) "
                "SELECT board, %s, created_at, auto_close FROM board_repos WHERE repo_id=%s "
                "ON CONFLICT (board, repo_id) DO UPDATE SET auto_close = br.auto_close AND excluded.auto_close",
                ids,
            ),
            (
                "INSERT INTO repo_mrs "
                "(repo_id, number, state, state_at, pipeline_status, pipeline_id, head_sha, updated_at) "
                "SELECT %s, number, state, state_at, pipeline_status, pipeline_id, head_sha, updated_at "
                "FROM repo_mrs WHERE repo_id=%s ON CONFLICT (repo_id, number) DO NOTHING",
                ids,
            ),
            (
                "INSERT INTO repo_checks (repo_id, head_sha, name, run_id, status, status_at, updated_at) "
                "SELECT %s, head_sha, name, run_id, status, status_at, updated_at "
                "FROM repo_checks WHERE repo_id=%s ON CONFLICT (repo_id, head_sha, name) DO NOTHING",
                ids,
            ),
            ("DELETE FROM repos WHERE id=%s", (other["id"],)),
        )


def _move_links(c, repo, old_paths):
    """Point the MR/PR links into `old_paths` at the repository's path, on the boards that link it. The `ref` stays
    as it was attached: it is the key of the link and of its mr_state."""
    names = [r["board"] for r in c.execute("SELECT board FROM board_repos WHERE repo_id=%s", (repo["id"],))]
    rows = c.execute(
        "SELECT id, links FROM tasks WHERE board = ANY(%s::text[]) "
        "AND EXISTS (SELECT 1 FROM unnest(%s::text[]) p WHERE position(p in lower(links)) > 0) ORDER BY id FOR UPDATE",
        (names, [f"/{p}/" for p in old_paths]),
    ).fetchall()
    writes = []
    for row in rows:
        links, hit = json.loads(row["links"]), False
        for link in links:
            m = _MR_URL.match(link.get("url") or "") if link.get("kind") in _KIND_PROVIDER else None
            if m is None:
                continue
            provider, host, path, _number = parse_mr(link["url"])
            if (provider, host) == (repo["provider"], repo["host"]) and path.lower() in old_paths:
                link["url"], hit = link["url"][: m.start(2)] + repo["path"] + link["url"][m.end(2) :], True
        if hit:
            writes.append(("UPDATE tasks SET links=%s WHERE id=%s", (json.dumps(links, ensure_ascii=False), row["id"])))
    if writes:
        c.batch(*writes)
    for name in names:  # short refs that already use the new name
        _complete_links(c, name)


def _unify(c, repo, others, path):
    """Make `repo` the only row of its repository, at `path` (which no other repository's row may hold)."""
    old = {r["path"].lower() for r in (repo, *others)} - {path.lower()}
    _absorb(c, repo, others)
    if repo["path"] != path:
        c.execute("UPDATE repos SET path=%s WHERE id=%s", (path, repo["id"]))
    repo = {**repo, "path": path}
    if old:
        _move_links(c, repo, sorted(old))
    return repo


def _claim_path(c, provider, host, path, external_id):
    """Before linking: the provider itself just told us that `path` is project `external_id`."""
    holder, same = _find(c, provider, host, path, external_id)
    if holder and holder["external_id"] not in ("", external_id):
        # Another repository had this path before. It keeps its boards and its webhook, not the path: until its next
        # event tells the new one it is named by its id (gitlab.com/projects/<id> leads to the project).
        parked = f"{'projects' if provider == 'gitlab' else 'repositories'}/{holder['external_id']}"
        there, _ = _find(c, provider, host, parked, "")
        _absorb(c, holder, [there] if there else [])
        c.execute("UPDATE repos SET path=%s WHERE id=%s", (parked, holder["id"]))
    elif holder and holder not in same:
        same.append(holder)  # linked by its path only
    if same:
        repo = next((r for r in same if r["hook_uid"]), same[0])  # link_repo() reports the webhook it replaces
        _unify(c, repo, [r for r in same if r is not repo], path)


def link_repo(board, spec, provider=None, *, hook=None, auto_close=None):
    """Link a repository to a board and complete the short refs its tasks already have. Idempotent. `hook`
    ({uid, token_hash, ref, external_id}) replaces the repository's webhook; the replaced one's provider id comes
    back as `old_hook_ref`. SYSTEM only: nothing here proves that the caller has access to the repository."""
    authz.require_system("linking a repository")
    provider, host, path = parse_repo(spec, provider)
    boards.require_existing(board)
    with _session(write=True) as c:
        if hook and hook["external_id"]:
            _claim_path(c, provider, host, path, hook["external_id"])
        repo = c.execute(
            "INSERT INTO repos(provider, host, path, created_at) VALUES(%s,%s,%s,%s) "
            "ON CONFLICT (provider, host, lower(path)) DO UPDATE SET path=excluded.path "
            "RETURNING id, provider, host, path, hook_ref AS old_hook_ref",
            (provider, host, path, _k._now()),
        ).fetchone()
        if hook:
            c.execute(
                "UPDATE repos SET hook_uid=%s, hook_token_hash=%s, hook_ref=%s, external_id=%s, last_event_at=NULL "
                "WHERE id=%s",
                (hook["uid"], hook["token_hash"], hook["ref"], hook["external_id"], repo["id"]),
            )
        c.execute(
            "INSERT INTO board_repos AS br (board, repo_id, created_at, auto_close) "
            "VALUES(%s,%s,%s,COALESCE(%s::boolean, TRUE)) "
            "ON CONFLICT (board, repo_id) DO UPDATE SET auto_close = COALESCE(%s::boolean, br.auto_close)",
            (board, repo["id"], _k._now(), auto_close, auto_close),
        )
        return {**dict(repo), "board": board, "tasks_updated": _complete_links(c, board)}


def unlink_repo(board, spec, provider=None):
    """Remove a repository from a board. One no board links any more is forgotten, with its MR states and its
    webhook credentials (`forgotten`), so whatever its hook still sends is refused."""
    authz.require_system("unlinking a repository")
    provider, host, path = parse_repo(spec, provider)
    boards.require_existing(board)
    with _session(write=True) as c:
        row = c.execute(
            "DELETE FROM board_repos br USING repos r WHERE r.id = br.repo_id AND br.board=%s AND r.provider=%s "
            "AND r.host=%s AND lower(r.path)=lower(%s) RETURNING r.id",
            (board, provider, host, path),
        ).fetchone()
        if not row:
            raise ValueError(f"{host}/{path} is not linked to board {board!r}")
        c.execute(boards.FORGET_UNLINKED_REPOS)
        left = c.execute("SELECT 1 FROM repos WHERE id=%s", (row["id"],)).fetchone()
    return {"ok": True, "forgotten": left is None}


def list_repos(board):
    """The repositories linked to a board."""
    boards.require_existing(board, "read")
    with _session(write=False) as c:
        rows = c.execute(
            "SELECT r.id, r.provider, r.host, r.path, r.external_id, "
            "(r.hook_uid IS NOT NULL OR (r.provider = 'github' AND r.external_id <> '')) AS webhook, "
            "r.last_event_at, br.auto_close FROM board_repos br JOIN repos r ON r.id = br.repo_id "
            "WHERE br.board=%s ORDER BY r.host, r.path",
            (board,),
            last=True,
        )
        return [{**dict(r), "url": web_url(r)} for r in rows]


def set_auto_close(board, repo_id, enabled):
    """Whether a merged MR of this repository closes the board's tasks. Board admin."""
    boards.require_existing(board, "admin")
    if not isinstance(enabled, bool):
        raise ValueError("auto_close must be true or false")
    with _session(write=True) as c:
        n = c.execute(
            "UPDATE board_repos SET auto_close=%s WHERE board=%s AND repo_id=%s", (enabled, board, repo_id), last=True
        ).rowcount
    if not n:
        raise ValueError("that repository is not linked to this board")


# ---- what webhooks report ----------------------------------------------------------------------


def hook_repo(uid):
    """The repository a webhook URL belongs to, or None. SYSTEM only: the row carries the token hash."""
    authz.require_system("hook_repo")
    with _session(write=False) as c:
        row = c.execute(
            "SELECT id, provider, host, path, hook_token_hash, hook_ref FROM repos WHERE hook_uid=%s", (uid,), last=True
        ).fetchone()
    return dict(row) if row else None


def hook_ref(repo_id):
    """The provider's id of a repository's webhook, '' when it has none. SYSTEM only."""
    authz.require_system("hook_ref")
    with _session(write=False) as c:
        row = c.execute("SELECT hook_ref FROM repos WHERE id=%s", (repo_id,), last=True).fetchone()
    return row["hook_ref"] if row else ""


def match_event(url, external_id="", at=None, *, provider=None, repo_id=None):
    """The linked repository an authenticated event is about: (row | None, "" | "moved" | "conflict"). Stamps its
    `last_event_at`. `url` and `external_id` ('' = not told) are the repository's in the payload, `at` is the time of
    the event there. With `repo_id` (the webhook of one repository) only that repository can match. SYSTEM only.

    The id decides, the path is what it is called today. A known id under a new path is a rename or a transfer, and
    the row and the links of its boards follow, unless the event is older than the last one (a redelivery). An id is
    only ever compared with the one the provider gave us when the repository was connected; a row without one is
    matched by its path alone. "conflict" is logged by the caller: the path belongs to the row of another repository,
    which an event never touches. It ends with the next event of that repository, or when one of them is added
    again."""
    authz.require_system("match_event")
    try:
        provider, host, path = parse_repo(url, provider)
    except ValueError:
        return None, ""
    with _session(write=True) as c:
        holder, same = _find(c, provider, host, path, external_id)
        if repo_id is not None:
            repo = next((r for r in (holder, *same) if r and r["id"] == repo_id), None)
        else:
            repo = holder or max(same, key=lambda r: r["last_event_at"] or 0, default=None)
        if repo is None:
            return None, ""
        known = repo in same
        if not known and external_id and repo["external_id"]:  # another repository took over the path
            return None, "conflict"
        if holder and holder is not repo and holder not in same:
            return None, "conflict"
        note, last = "", repo["last_event_at"]
        if known and (last is None or (at is not None and at >= last - RENAME_SLACK_SECS)):
            repo = holder or repo
            note = "moved" if repo["path"] != path or len(same) > 1 else ""
            if note:
                repo = _unify(c, repo, [r for r in same if r["id"] != repo["id"]], path)
        elif not known and same:
            note = "conflict"  # linked twice: by path here, by id there
        c.execute("UPDATE repos SET last_event_at=%s WHERE id=%s", (_k._now(), repo["id"]), last=True)
    return {f: repo[f] for f in ("id", "provider", "host", "path")}, note


def app_removed(github_ids):
    """The GitHub App lost access to these repositories: no more events. They stay linked. SYSTEM only."""
    authz.require_system("app_removed")
    with _session(write=True) as c:
        c.execute(
            "UPDATE repos SET external_id='' WHERE provider='github' AND external_id = ANY(%s::text[])",
            ([str(i) for i in github_ids],),
            last=True,
        )


def board_rules(url):
    """{board: auto_close} of the boards that link the repository of an MR/PR URL. SYSTEM only."""
    authz.require_system("board_rules")
    parsed = parse_mr(url)
    if parsed is None:
        return {}
    with _session(write=False) as c:
        rows = c.execute(
            "SELECT br.board, br.auto_close FROM board_repos br JOIN repos r ON r.id = br.repo_id "
            "WHERE r.provider=%s AND r.host=%s AND lower(r.path)=lower(%s)",
            parsed[:3],
            last=True,
        )
        return {r["board"]: r["auto_close"] for r in rows}


def _record_stmt(repo, number, state="", state_at=None, pipeline_status="", pipeline_id=None, head_sha=""):
    return (
        "INSERT INTO repo_mrs AS m "
        "(repo_id, number, state, state_at, pipeline_status, pipeline_id, head_sha, updated_at) "
        "SELECT id, %s, %s, %s::float8, %s, %s::bigint, %s, %s FROM repos "
        "WHERE provider=%s AND host=%s AND lower(path)=lower(%s) "
        "ON CONFLICT (repo_id, number) DO UPDATE SET "
        "state = CASE WHEN excluded.state = '' OR excluded.state_at < m.state_at THEN m.state ELSE excluded.state END, "
        "head_sha = CASE WHEN excluded.head_sha = '' OR excluded.state_at < m.state_at THEN m.head_sha "
        "ELSE excluded.head_sha END, "
        "state_at = GREATEST(m.state_at, excluded.state_at), "
        "pipeline_status = CASE WHEN excluded.pipeline_status = '' OR excluded.pipeline_id < m.pipeline_id "
        "THEN m.pipeline_status ELSE excluded.pipeline_status END, "
        "pipeline_id = GREATEST(m.pipeline_id, excluded.pipeline_id), updated_at = excluded.updated_at "
        "RETURNING state, pipeline_status",
        (number, state, state_at, pipeline_status, pipeline_id, head_sha, _k._now(), *repo),
    )


def record_mr(url, state="", state_at=None, pipeline_status="", pipeline_id=None, head_sha=""):
    """Remember what a webhook said about an MR of a linked repository. Deliveries can arrive out of order: a
    state older than the stored one (`state_at`) or a pipeline older than the stored one (`pipeline_id`) is
    dropped, and '' means "not told". Returns the resulting {state, pipeline_status}, or None when no board links
    the repository. SYSTEM only."""
    authz.require_system("record_mr")
    parsed = parse_mr(url)
    if parsed is None or parsed[1] is None:
        return None
    with _session(write=True) as c:
        row = c.execute(
            *_record_stmt(parsed[:3], parsed[3], state, state_at, pipeline_status, pipeline_id, head_sha), last=True
        ).fetchone()
    return dict(row) if row else None


# GitHub has no pipeline: a commit has any number of workflows and checks, each reported on its own. The status of
# a PR is the worst one of its head commit.
_LOCK_REPO = "SELECT id FROM repos WHERE provider=%s AND host=%s AND lower(path)=lower(%s) FOR NO KEY UPDATE"
_CHECKS_TO_PRS = (
    "UPDATE repo_mrs m SET pipeline_status = COALESCE((SELECT CASE "
    "WHEN bool_or(c.status = 'failed') THEN 'failed' WHEN bool_or(c.status = 'running') THEN 'running' "
    "WHEN bool_or(c.status = 'pending') THEN 'pending' WHEN bool_or(c.status = 'canceled') THEN 'canceled' "
    "WHEN COUNT(*) > 0 THEN 'success' END "
    "FROM repo_checks c WHERE c.repo_id = m.repo_id AND c.head_sha = m.head_sha), '') "
    "FROM repos r WHERE r.id = m.repo_id AND r.provider=%s AND r.host=%s AND lower(r.path)=lower(%s) "
    "AND {} RETURNING r.provider, r.host, r.path, m.number, m.state, m.pipeline_status"
)


def record_pr(url, state, state_at, head_sha):
    """record_mr() for a GitHub PR: its pipeline status is that of the checks known for its head commit, so a new
    push starts from nothing. Returns {state, pipeline_status}, or None when no board links the repository."""
    authz.require_system("record_pr")
    parsed = parse_mr(url)
    if parsed is None or parsed[1] is None:
        return None
    repo, number = parsed[:3], parsed[3]
    with _session(write=True) as c:
        row = c.batch(
            (_LOCK_REPO, repo),  # events of one repository in turn: each one then counts all the others
            _record_stmt(repo, number, state, state_at, head_sha=head_sha),
            (_CHECKS_TO_PRS.format("m.number=%s"), (*repo, number)),
            last=True,
        )[2].fetchone()
    return {"state": row["state"], "pipeline_status": row["pipeline_status"]} if row else None


def record_check(repo_url, sha, name, run_id, status, at):
    """Remember one workflow or check of a commit: the newest run counts, and of one run the newest report.
    Returns the PRs whose head it is, as {url, state, pipeline_status}. SYSTEM only."""
    authz.require_system("record_check")
    try:
        repo = parse_repo(repo_url)
    except ValueError:
        return []
    with _session(write=True) as c:
        rows = c.batch(
            (_LOCK_REPO, repo),
            (
                "INSERT INTO repo_checks AS c (repo_id, head_sha, name, run_id, status, status_at, updated_at) "
                "SELECT id, %s, %s, %s, %s, %s, %s FROM repos "
                "WHERE provider=%s AND host=%s AND lower(path)=lower(%s) "
                "ON CONFLICT (repo_id, head_sha, name) DO UPDATE SET run_id=excluded.run_id, status=excluded.status, "
                "status_at=excluded.status_at, updated_at=excluded.updated_at "
                "WHERE excluded.run_id > c.run_id OR (excluded.run_id = c.run_id AND (excluded.status_at > c.status_at "
                "OR (excluded.status_at = c.status_at AND c.status IN ('running', 'pending'))))",
                (sha, name, run_id, status, at, _k._now(), *repo),
            ),
            (_CHECKS_TO_PRS.format("m.head_sha=%s"), (*repo, sha)),
            last=True,
        )[2].fetchall()
    return [{"url": mr_url(r, r["number"]), "state": r["state"], "pipeline_status": r["pipeline_status"]} for r in rows]


def mrs_with_head(repo_url, sha):
    """URLs of the known MRs whose head is commit `sha`: a branch pipeline names a commit, not an MR. SYSTEM only."""
    authz.require_system("mrs_with_head")
    try:
        repo = parse_repo(repo_url)
    except ValueError:
        return []
    with _session(write=False) as c:
        rows = c.execute(
            "SELECT r.provider, r.host, r.path, m.number FROM repo_mrs m JOIN repos r ON r.id = m.repo_id "
            "WHERE r.provider=%s AND r.host=%s AND lower(r.path)=lower(%s) AND m.head_sha=%s ORDER BY m.number",
            (*repo, sha),
            last=True,
        )
        return [mr_url(r, r["number"]) for r in rows]


def import_mrs(board, spec, mrs):
    """Record a list of {number, state, state_at, head_sha} read from the provider and show it on the board's
    tasks. No task changes status: only what happens from now on closes tasks. SYSTEM only."""
    authz.require_system("import_mrs")
    repo = parse_repo(spec)
    kind, page = ("pr", "/pull/") if repo[0] == "github" else ("mr", "/-/merge_requests/")
    with _session(write=True) as c:
        if mrs:
            c.batch(*(_record_stmt(repo, m["number"], m["state"], m["state_at"], head_sha=m["head_sha"]) for m in mrs))
        c.execute(
            "INSERT INTO mr_state AS s (task_id, ref, state, pipeline_status, checked_at) "
            "SELECT DISTINCT t.id, lk->>'ref', m.state, m.pipeline_status, %s::float8 "
            "FROM tasks t CROSS JOIN LATERAL jsonb_array_elements(t.links::jsonb) lk "
            "JOIN repos r ON r.provider=%s AND r.host=%s AND lower(r.path)=lower(%s) "
            "JOIN repo_mrs m ON m.repo_id = r.id "
            "AND lower(lk->>'url') = lower('https://' || r.host || '/' || r.path || %s || m.number) "
            "WHERE t.board=%s AND lk->>'kind'=%s "
            "ON CONFLICT (task_id, ref) DO UPDATE SET state = excluded.state, checked_at = excluded.checked_at, "
            "pipeline_status = COALESCE(NULLIF(excluded.pipeline_status, ''), s.pipeline_status)",
            (_k._now(), *repo, page, board, kind),
            last=True,
        )
    return len(mrs)

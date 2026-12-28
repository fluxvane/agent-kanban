"""GitHub / GitLab webhooks: `POST /hooks/github`, `POST /hooks/gitlab`, `POST /hooks/gitlab/<hook id>`.

`/hooks/gitlab/<hook id>` is the webhook of one repository, set up from the board page (integrations/connect.py):
it has its own random token (only the SHA-256 is stored) and may only speak about MRs of that repository, to the
boards that link it. The two other routes use one operator-configured secret for everything.

These routes bypass session/token auth and are authenticated ONLY by signature, and they fail
closed: with no secret configured every request gets the same generic 401 as a bad signature.

  GitHub  `X-Hub-Signature-256: sha256=<hex>` = HMAC-SHA256(secret, RAW body), checked with
          hmac.compare_digest BEFORE the body is parsed (a re-serialized body would not match).
  GitLab  `X-Gitlab-Token` == secret (compare_digest); GitLab sends it as plain text.

Every authentication failure is the same 401 body (no oracle). The secret comes from
`KANBAN_WEBHOOK_GITHUB_SECRET` / `KANBAN_WEBHOOK_GITLAB_SECRET` or `[webhook] github_secret` /
`gitlab_secret` and is never logged.

Field names, verified against the official docs (2026-10-01):
- GitHub signature + headers: https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
  and https://docs.github.com/en/webhooks/webhook-events-and-payloads#delivery-headers
  (`X-GitHub-Event`, `X-GitHub-Delivery`). `pull_request` event: `action` == "closed",
  `pull_request.merged` (bool), `pull_request.html_url`; example payloads:
  https://github.com/octokit/webhooks/tree/main/payload-examples/api.github.com/pull_request
- GitLab: https://docs.gitlab.com/user/project/integrations/webhook_events/ (Merge request events,
  Pipeline events) and https://docs.gitlab.com/user/project/integrations/webhooks/ (request headers).
  `Merge Request Hook`: `object_kind` == "merge_request", `object_attributes.action` in
  {open, close, reopen, update, approved, unapproved, merge}, `object_attributes.state`
  (opened|closed|merged|locked), `object_attributes.url`. `Pipeline Hook`: `object_kind` == "pipeline",
  `object_attributes.status`, `merge_request.url` / `merge_request.state` (absent for branch pipelines).

Replay protection: the delivery id (GitHub `X-GitHub-Delivery`; GitLab `Idempotency-Key`, which is
stable across retries, else `webhook-id`, else `X-Gitlab-Event-UUID`, which recursive hooks share)
is recorded in `webhook_deliveries`; a repeat answers 200 `{"status":"duplicate"}` and does nothing.
gc forgets ids older than 7 days.

Effects (all as the SYSTEM principal, matched by normalized PR/MR URL against `pr`/`mr` links):
- merged -> tasks in `[webhook] close_from` (default review, waiting_ci; env KANBAN_WEBHOOK_CLOSE_FROM)
  go to `done` via merge_poller.close_merged (the same transactional close as the poller, which stays
  as the fallback); a task in any other status is left alone;
- closed without merge -> an `mr_closed` note on the matching open tasks, no status change;
- GitLab merge/close/pipeline events also refresh `mr_state` of the matching tasks, closed ones included (a task
  is often closed before its MR merges);
- for a repository linked to a board (core/repos.py) every MR and pipeline event is remembered, so an MR attached
  to a task later shows its state at once, and out-of-order deliveries are dropped;
- the webhook of the GitHub App (integrations/github_app.py) also arrives at `/hooks/github`: `pull_request`,
  `workflow_run` and `check_suite` refresh the PR state on the boards that link the repository, and
  `installation` / `installation_repositories` tell when the App lost access to one;
- an event of a linked repository under a new path (renamed, transferred) moves the repository and its task links
  there. It is recognized by the provider's id, stored when it was connected (repos.match_event): on GitLab only from
  the repository's own webhook, on GitHub from the App's. An event that fits no linked repository leaves no
  "last event" on the board.
The response is a small summary of task ids; payload content is never echoed.
"""

import hashlib
import hmac
import json
import time
from datetime import datetime
from urllib.parse import urlsplit

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.core import repos
from agent_kanban.integrations import merge_poller
from agent_kanban.server import runtime

ROUTES = {"/hooks/github": "github", "/hooks/gitlab": "gitlab"}
REPO_HOOK_PREFIX = "/hooks/gitlab/"
CLOSE_FROM_DEFAULT = ("review", "waiting_ci")
_TAIL_SEGMENTS = frozenset({"diffs", "commits", "pipelines", "files", "checks"})
_UNAUTHORIZED = (401, {"error": "unauthorized"})
MAX_DELIVERY_ID = 128


def secret(source):
    """The configured secret for `source` ('' = endpoint disabled)."""
    return config.setting(
        "webhook", f"{source}_secret", "", env=f"KANBAN_WEBHOOK_{source.upper()}_SECRET", cast=str
    ).strip()


def close_from():
    """Statuses a merged event may close tasks from."""
    v = config.setting("webhook", "close_from", list(CLOSE_FROM_DEFAULT), env="KANBAN_WEBHOOK_CLOSE_FROM", cast=None)
    if isinstance(v, str):
        v = v.split(",")
    out = tuple(s.strip() for s in v if isinstance(s, str) and s.strip() in k.OPEN)
    return out or CLOSE_FROM_DEFAULT


# --- authentication ---------------------------------------------------------------------------


def verify_github(secret_, signature, raw):
    expected = "sha256=" + hmac.new(secret_.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), (signature or "").encode())


def verify_gitlab(secret_, token):
    return hmac.compare_digest(secret_.encode(), (token or "").encode())


# --- URL matching -----------------------------------------------------------------------------


def normalize_url(url):
    """Comparison key for a PR/MR URL: `host[:port]/path`, lowercased, scheme/credentials/query/
    fragment/trailing slash dropped, default ports dropped, and a trailing page of the PR/MR
    (`/diffs`, `/commits`, `/pipelines`, `/files`, `/checks` after the numeric id) removed.
    None when it is not an http(s) URL with a host."""
    try:
        u = urlsplit((url or "").strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        return None
    segs = [s for s in u.path.split("/") if s]
    if len(segs) >= 2 and segs[-1].lower() in _TAIL_SEGMENTS and segs[-2].isdigit():
        segs.pop()
    host = u.hostname.lower()
    if port not in (None, 80, 443):
        host = f"{host}:{port}"
    return (host + "/" + "/".join(segs)).lower().rstrip("/")


def _matches(statuses, key, boards=None):
    """[(task_id, status, links, board)] of the tasks in `statuses` with pr/mr links whose URL normalizes to `key`
    (more than one when the MR was attached under two refs), on any board or only on `boards`. The SQL prefilter (last
    two path segments, e.g. `pull/42`) keeps the JSON scan to a handful of rows; the exact comparison is done here."""
    needle = "/".join(key.split("/")[-2:]).lower()
    with k._session(write=False) as c:
        rows = c.execute(
            "SELECT id, status, links, board FROM tasks WHERE status = ANY(%s::text[]) "
            "AND position(%s in lower(links)) > 0 AND (%s::text[] IS NULL OR board = ANY(%s::text[]))",
            (list(statuses), needle, boards, boards),
            last=True,
        ).fetchall()
    out = []
    for r in rows:
        try:
            links = json.loads(r["links"] or "[]")
        except (ValueError, TypeError):
            continue
        hits = [
            lnk
            for lnk in links
            if isinstance(lnk, dict) and lnk.get("kind") in ("pr", "mr") and normalize_url(lnk.get("url")) == key
        ]
        if hits:
            out.append((r["id"], r["status"], hits, r["board"]))
    return out


# --- effects ----------------------------------------------------------------------------------


def _timestamp(value):
    """Epoch seconds of a GitLab time (`2026-01-31T10:00:00Z` or `2026-01-31 10:00:00 UTC`), or None."""
    try:
        d = datetime.fromisoformat(value.replace(" UTC", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return d.timestamp() if d.tzinfo else None


def _linked(url, scope):
    """(boards to look at | None for all, {board: auto_close})."""
    rules = repos.board_rules(url)
    return (list(rules) if scope else None), rules


def _event_time(*objects):
    """When the event happened, as far as its payload tells: the newest time in it, or None."""
    names = ("updated_at", "finished_at", "created_at")
    times = [_timestamp(o.get(n)) for o in objects if isinstance(o, dict) for n in names]
    return max((t for t in times if t is not None), default=None)


def _match_repo(url, external_id, at, provider, repo_id=None):
    """The linked repository an event is about, or None (repos.match_event), with `reported`: its path in the event,
    which is an old one when the event was redelivered after a rename."""
    ext = str(external_id) if type(external_id) is int else ""
    row, note = repos.match_event(url, ext, at, provider=provider, repo_id=repo_id)
    if note == "moved":
        runtime.log("linked repository moved", provider=provider, repo=row["id"])
    elif note == "conflict" or (row is None and repo_id is not None):
        runtime.log(
            "webhook event does not match the linked repository; add the repository again on the board page",
            level="warning",
            provider=provider,
            project=ext,
            repo=row["id"] if row else repo_id,
        )
    return row and {**row, "moved": note == "moved", "reported": repos.parse_repo(url, provider)[2].lower()}


def _own_repo(p, repo_id):
    """The repository of a repository's own webhook, if that is the one the payload is about."""
    project, attrs, mr = p.get("project"), p.get("object_attributes"), p.get("merge_request")
    url = project.get("web_url") if isinstance(project, dict) else None
    external_id = project.get("id") if isinstance(project, dict) else None
    if not isinstance(url, str):
        named = [o["url"] for o in (mr, attrs) if isinstance(o, dict) and isinstance(o.get("url"), str)]
        parsed = next((m for m in map(repos.parse_mr, named) if m and m[1]), None)
        url = f"https://{parsed[1]}/{parsed[2]}" if parsed else ""
    return _match_repo(url, external_id, _event_time(attrs), "gitlab", repo_id)


def _own_url(url, repo):
    """The URL of an MR of this repository under the path the board knows; None for any other repository."""
    parsed = repos.parse_mr(url)
    if (
        parsed is None
        or parsed[:2] != (repo["provider"], repo["host"])
        or parsed[2].lower() not in (repo["path"].lower(), repo["reported"])
    ):
        return None
    return repos.mr_url(repo, parsed[3])


def _merged(url, *, gitlab, scope=None, own=True):
    """`own=False`: the boards that link the repository at this path mean another one, their tasks stay as they are."""
    key = normalize_url(url)
    if key is None:
        return {"closed": []}
    allowed = close_from()
    boards, rules = _linked(url, scope)
    matches = _matches(k.STATUSES, key, boards)
    closed = [
        tid
        for tid, status, links, board in matches
        if status in allowed
        and (rules.get(board, True) if own else board not in rules)
        and merge_poller.close_merged(tid, links[0]["url"], allowed)
    ]
    out = {"closed": closed}
    if gitlab:
        out["synced"] = _sync_mr_state(matches, "merged", None)
    return out


def _closed(url, *, gitlab, scope=None):
    key = normalize_url(url)
    if key is None:
        return {"closed": []}
    matches = _matches(k.STATUSES, key, _linked(url, scope)[0])
    noted = []
    for tid, status, links, _board in matches:
        if status not in k.OPEN:
            continue
        with k._session(write=True) as c:
            c.execute(*k._event_stmt(tid, "SYSTEM", "mr_closed", links[0]["url"]), last=True)
        noted.append(tid)
    out = {"closed": [], "noted": noted}
    if gitlab:
        out["synced"] = _sync_mr_state(matches, "closed", None)
    return out


def _sync_mr_state(matches, state, pipeline_status):
    """Refresh mr_state of the matching links. `None` keeps what is stored."""
    synced = []
    for tid, _status, links, _board in matches:
        for ref in (lnk["ref"] for lnk in links):
            with k._session(write=False) as c:
                row = c.execute(
                    "SELECT state, pipeline_status FROM mr_state WHERE task_id=%s AND ref=%s", (tid, ref), last=True
                ).fetchone()
            old_state, old_pipeline = (row["state"], row["pipeline_status"]) if row else ("", "")
            k.sync_mr_state(
                tid, ref, state or old_state or "opened", old_pipeline if pipeline_status is None else pipeline_status
            )
        synced.append(tid)
    return synced


_CONCLUSIONS = {
    "success": "success",
    "neutral": "success",
    "skipped": "success",
    "failure": "failed",
    "timed_out": "failed",
    "startup_failure": "failed",
    "action_required": "pending",
    "cancelled": "canceled",
    "stale": "canceled",
}
_PR_WORKFLOW_EVENTS = ("push", "pull_request", "pull_request_target")  # a nightly run says nothing about a PR


def _github(event, p):
    row, repo, pr = None, p.get("repository"), p.get("pull_request")
    if isinstance(repo, dict) and isinstance(repo.get("html_url"), str):
        row = _match_repo(repo["html_url"], repo.get("id"), _event_time(p.get(event), repo), "github")
    elif isinstance(pr, dict) and isinstance(pr.get("html_url"), str):
        row = _match_repo(pr["html_url"].partition("/pull/")[0], None, None, "github")
    if event == "pull_request":
        return _github_pr(p, row)
    if event in ("workflow_run", "check_suite"):
        return _github_check(event, p.get(event), row) if row else None
    gone = {
        ("installation", "deleted"): "repositories",
        ("installation_repositories", "removed"): "repositories_removed",
    }
    rows = p.get(gone.get((event, p.get("action"))))
    if isinstance(rows, list):
        repos.app_removed([r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), int)])
        return {"closed": []}
    return {"closed": []} if row and row["moved"] else None


def _show(prs):
    """Show PR states on the tasks of the boards that link the repository, and only there: a private repository's
    state is not for whoever pastes its URL."""
    synced = []
    for pr in prs:
        matches = _matches(k.STATUSES, normalize_url(pr["url"]), list(repos.board_rules(pr["url"])))
        synced += _sync_mr_state(matches, pr["state"], pr["pipeline_status"])
    return synced


def _github_pr(p, row):
    pr = p.get("pull_request")
    url = pr.get("html_url") if isinstance(pr, dict) else None
    if not isinstance(url, str):
        return None
    closed, merged = p.get("action") == "closed", pr.get("merged") is True
    state = "merged" if merged else "closed" if closed else {"open": "opened", "closed": "closed"}.get(pr.get("state"))
    own, known = _own_url(url, row) if row else None, None
    if state and own:
        head = pr.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        known = repos.record_pr(own, state, _timestamp(pr.get("updated_at")), sha if isinstance(sha, str) else "")
    if not closed and not known:
        return None
    out = {"closed": []}
    if closed:
        done = [_merged(own, gitlab=False) if merged else _closed(own, gitlab=False)] if own else []
        if own is None or normalize_url(own) != normalize_url(url):  # boards that paste the URL without linking
            done.append(_merged(url, gitlab=False, own=False) if merged else _closed(url, gitlab=False))
        out = {key: [tid for d in done for tid in d[key]] for key in done[0]}
    if known:
        out["synced"] = _show([{"url": own, **known}])
    return out


def _github_check(event, run, row):
    """`workflow_run` covers GitHub Actions, `check_suite` every other CI (only its end: GitHub sends the start of
    a suite to nobody but the App that owns it)."""
    if not isinstance(run, dict):
        return None
    if event == "workflow_run":
        if run.get("event") not in _PR_WORKFLOW_EVENTS:
            return None
        name = f"workflow:{run.get('workflow_id')}:{run['event']}"
    else:
        app = run.get("app")
        if not isinstance(app, dict) or app.get("slug") == "github-actions":
            return None
        name = f"app:{app.get('id')}"
    if run.get("status") == "completed":
        status = _CONCLUSIONS.get(run.get("conclusion"))
    else:
        status = "running" if run.get("status") == "in_progress" else "pending"
    sha, run_id, at = run.get("head_sha"), run.get("id"), _timestamp(run.get("updated_at"))
    if not status or not isinstance(sha, str) or not sha or not isinstance(run_id, int) or at is None:
        return None
    return {"closed": [], "synced": _show(repos.record_check(repos.web_url(row), sha, name, run_id, status, at))}


def _gitlab_mr(p, scope):
    attrs = p.get("object_attributes")
    if not isinstance(attrs, dict) or not isinstance(attrs.get("url"), str):
        return None
    url, action, state = attrs["url"], attrs.get("action"), attrs.get("state")
    if scope:
        url = _own_url(url, scope)
        if url is None:
            return None
    known = None
    if state in ("opened", "closed", "merged"):
        commit = attrs.get("last_commit")
        sha = commit.get("id") if isinstance(commit, dict) else None
        known = repos.record_mr(
            url, state, _timestamp(attrs.get("updated_at")), head_sha=sha if isinstance(sha, str) else ""
        )
    if action == "merge" and state in (None, "merged"):
        return _merged(url, gitlab=True, scope=scope)
    if action == "close":
        return _closed(url, gitlab=True, scope=scope)
    if known:  # opened, reopened, updated: only tracked for linked repositories
        matches = _matches(k.STATUSES, normalize_url(url), _linked(url, scope)[0])
        return {"closed": [], "synced": _sync_mr_state(matches, known["state"], known["pipeline_status"] or None)}
    return None


def _gitlab_pipeline(p, scope):
    attrs, mr, project = p.get("object_attributes"), p.get("merge_request"), p.get("project")
    if not isinstance(attrs, dict) or not isinstance(attrs.get("status"), str):
        return None
    status = attrs["status"]
    pipeline_id = attrs.get("id") if isinstance(attrs.get("id"), int) else None
    state = None
    if isinstance(mr, dict) and isinstance(mr.get("url"), str):
        urls = [mr["url"]]
        state = mr.get("state") if isinstance(mr.get("state"), str) else None
    elif isinstance(project, dict) and isinstance(attrs.get("sha"), str) and attrs["sha"] and not attrs.get("tag"):
        # A branch pipeline: no MR in the payload.
        urls = repos.mrs_with_head(repos.web_url(scope) if scope else project.get("web_url"), attrs["sha"])
    else:
        return None
    if scope:
        urls = [_own_url(u, scope) for u in urls]
    urls = [u for u in urls if normalize_url(u)]
    if not urls:
        return None
    synced = []
    for url in urls:
        # The MR state in a pipeline event has no time of its own: time 0 never overrides a dated one.
        known = repos.record_mr(url, state or "", 0, status, pipeline_id)
        matches = _matches(k.STATUSES, normalize_url(url), _linked(url, scope)[0])
        synced += _sync_mr_state(
            matches, known["state"] if known else state, known["pipeline_status"] if known else status
        )
    return {"closed": [], "synced": synced}


def _gitlab(p, repo_id=None):
    """`repo_id`: the delivery came to the webhook of this repository, and may only speak about it."""
    scope = None
    if repo_id is not None:
        scope = _own_repo(p, repo_id)
        if scope is None:
            return None
    kind = p.get("object_kind")
    if kind == "merge_request":
        return _gitlab_mr(p, scope)
    if kind == "pipeline":
        return _gitlab_pipeline(p, scope)
    return None


# --- replay protection ------------------------------------------------------------------------


def _delivery_id(source, headers):
    if source == "github":
        return headers.get("X-GitHub-Delivery")
    return headers.get("Idempotency-Key") or headers.get("webhook-id") or headers.get("X-Gitlab-Event-UUID")


def _claim(source, delivery_id):
    """Record the delivery; False if it was already recorded (a replay or a provider retry)."""
    with k._session(write=True) as c:
        cur = c.execute(
            "INSERT INTO webhook_deliveries(delivery_id, source, received_at) VALUES(%s,%s,%s) "
            "ON CONFLICT (delivery_id) DO NOTHING",
            (delivery_id, source, time.time()),
            last=True,
        )
        return cur.rowcount == 1


def _release(delivery_id):
    """Forget a delivery whose processing failed, so the provider's redelivery is not dropped."""
    try:
        with k._session(write=True) as c:
            c.execute("DELETE FROM webhook_deliveries WHERE delivery_id=%s", (delivery_id,), last=True)
    except Exception:
        pass


# --- entry point ------------------------------------------------------------------------------


def handle_repo(uid, headers, raw):
    """One delivery to the webhook of a single repository. Returns (http status, JSON-able dict)."""
    with runtime.as_system():
        repo = repos.hook_repo(uid) if 0 < len(uid) <= MAX_DELIVERY_ID else None
        sent = hashlib.sha256((headers.get("X-Gitlab-Token") or "").encode()).hexdigest()
        if not hmac.compare_digest(sent, repo["hook_token_hash"] if repo else "") or not repo:
            return _UNAUTHORIZED
    return _apply("gitlab", headers, raw, repo["id"])


def handle(source, headers, raw):
    """Authenticate and apply one delivery. Returns (http status, JSON-able dict)."""
    sec = secret(source)
    if not sec:
        return _UNAUTHORIZED  # fail closed: no secret configured = nothing is authenticated
    if source == "github":
        ok = verify_github(sec, headers.get("X-Hub-Signature-256"), raw)
    else:
        ok = verify_gitlab(sec, headers.get("X-Gitlab-Token"))
    if not ok:
        return _UNAUTHORIZED
    return _apply(source, headers, raw)


def _apply(source, headers, raw, repo_id=None):
    """Apply an authenticated delivery."""
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return 415, {"error": "set the webhook content type to application/json"}
    try:
        payload = json.loads(raw)
    except (ValueError, KeyError, RecursionError):
        return 400, {"error": "bad payload"}
    if not isinstance(payload, dict):
        return 400, {"error": "bad payload"}

    delivery = _delivery_id(source, headers)
    if delivery is not None and not (0 < len(delivery) <= MAX_DELIVERY_ID):
        return 400, {"error": "bad delivery id"}
    try:
        with runtime.as_system():
            if delivery is not None and not _claim(source, delivery):
                return 200, {"status": "duplicate"}
            try:
                if source == "github":
                    out = _github(headers.get("X-GitHub-Event"), payload)
                else:
                    out = _gitlab(payload, repo_id)
            except BaseException:
                if delivery is not None:
                    _release(delivery)
                raise
    except Exception as e:
        runtime.log("webhook failed", level="error", source=source, error=type(e).__name__)
        return 500, {"error": "internal"}
    return 200, out if out is not None else {"status": "ignored"}

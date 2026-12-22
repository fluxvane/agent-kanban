"""GitHub / GitLab webhooks: `POST /hooks/github`, `POST /hooks/gitlab`.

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
  to a task later shows its state at once, and out-of-order deliveries are dropped.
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


def _matches(statuses, key):
    """[(task_id, status, link)] of the tasks in `statuses` with a pr/mr link whose URL normalizes
    to `key`. The SQL prefilter (last two path segments, e.g. `pull/42`) keeps the JSON scan to a
    handful of rows; the exact comparison is done here."""
    needle = "/".join(key.split("/")[-2:]).lower()
    with k._session(write=False) as c:
        rows = c.execute(
            "SELECT id, status, links FROM tasks WHERE status = ANY(%s::text[]) AND position(%s in lower(links)) > 0",
            (list(statuses), needle),
            last=True,
        ).fetchall()
    out = []
    for r in rows:
        try:
            links = json.loads(r["links"] or "[]")
        except (ValueError, TypeError):
            continue
        for lnk in links:
            if isinstance(lnk, dict) and lnk.get("kind") in ("pr", "mr") and normalize_url(lnk.get("url")) == key:
                out.append((r["id"], r["status"], lnk))
                break
    return out


# --- effects ----------------------------------------------------------------------------------


def _timestamp(value):
    """Epoch seconds of a GitLab time (`2026-01-31T10:00:00Z` or `2026-01-31 10:00:00 UTC`), or None."""
    try:
        d = datetime.fromisoformat(value.replace(" UTC", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return d.timestamp() if d.tzinfo else None


def _merged(url, *, gitlab):
    key = normalize_url(url)
    if key is None:
        return {"closed": []}
    allowed = close_from()
    matches = _matches(k.STATUSES, key)
    closed = [
        tid for tid, status, lnk in matches if status in allowed and merge_poller.close_merged(tid, lnk["url"], allowed)
    ]
    out = {"closed": closed}
    if gitlab:
        out["synced"] = _sync_mr_state(matches, "merged", None)
    return out


def _closed(url, *, gitlab):
    key = normalize_url(url)
    if key is None:
        return {"closed": []}
    matches = _matches(k.STATUSES, key)
    noted = []
    for tid, status, lnk in matches:
        if status not in k.OPEN:
            continue
        with k._session(write=True) as c:
            c.execute(*k._event_stmt(tid, "SYSTEM", "mr_closed", lnk["url"]), last=True)
        noted.append(tid)
    out = {"closed": [], "noted": noted}
    if gitlab:
        out["synced"] = _sync_mr_state(matches, "closed", None)
    return out


def _sync_mr_state(matches, state, pipeline_status):
    """Refresh mr_state of the matching GitLab MR links. `None` keeps what is stored."""
    synced = []
    for tid, _status, lnk in matches:
        if lnk.get("kind") != "mr":
            continue
        ref = lnk["ref"]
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


def _github(event, p):
    if event != "pull_request" or not isinstance(p.get("pull_request"), dict) or p.get("action") != "closed":
        return None
    pr = p["pull_request"]
    url = pr.get("html_url")
    if not isinstance(url, str):
        return None
    return (_merged if pr.get("merged") is True else _closed)(url, gitlab=False)


def _gitlab(p):
    kind = p.get("object_kind")
    if kind == "merge_request":
        attrs = p.get("object_attributes")
        if not isinstance(attrs, dict) or not isinstance(attrs.get("url"), str):
            return None
        action, state = attrs.get("action"), attrs.get("state")
        known = None
        if state in ("opened", "closed", "merged"):
            known = repos.record_mr(attrs["url"], state, _timestamp(attrs.get("updated_at")))
        if action == "merge" and state in (None, "merged"):
            return _merged(attrs["url"], gitlab=True)
        if action == "close":
            return _closed(attrs["url"], gitlab=True)
        if known:  # opened, reopened, updated: only tracked for linked repositories
            matches = _matches(k.STATUSES, normalize_url(attrs["url"]))
            return {"closed": [], "synced": _sync_mr_state(matches, known["state"], known["pipeline_status"] or None)}
        return None
    if kind == "pipeline":
        attrs, mr = p.get("object_attributes"), p.get("merge_request")
        if not (isinstance(attrs, dict) and isinstance(mr, dict) and isinstance(mr.get("url"), str)):
            return None
        status = attrs.get("status")
        key = normalize_url(mr["url"])
        if key is None or not isinstance(status, str):
            return None
        state = mr.get("state") if isinstance(mr.get("state"), str) else None
        pipeline_id = attrs.get("id") if isinstance(attrs.get("id"), int) else None
        # The MR state in a pipeline event has no time of its own: time 0 never overrides a dated one.
        known = repos.record_mr(mr["url"], state or "", 0, status, pipeline_id)
        if known:
            state, status = known["state"], known["pipeline_status"]
        return {"closed": [], "synced": _sync_mr_state(_matches(k.STATUSES, key), state, status)}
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
                out = _github(headers.get("X-GitHub-Event"), payload) if source == "github" else _gitlab(payload)
            except BaseException:
                if delivery is not None:
                    _release(delivery)
                raise
    except Exception as e:
        runtime.log("webhook failed", level="error", source=source, error=type(e).__name__)
        return 500, {"error": "internal"}
    return 200, out if out is not None else {"status": "ignored"}

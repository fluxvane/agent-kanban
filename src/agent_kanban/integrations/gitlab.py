"""GitLab MR state lookups for `agent-kanban mr-sync`. Stdlib only (urllib).

The token is read fresh from KANBAN_GITLAB_TOKEN or `glab auth token` on every
call and is never written to the DB, a log file or an event message.
"""

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from os import environ

DEFAULT_HOST = "gitlab.com"

# Full URL: https://<host>/<group>/<subgroup...>/<project>/-/merge_requests/<iid>
_URL_RE = re.compile(r"^https://([^/]+)/(.+?)/-/merge_requests/(\d+)(?:[/?#].*)?$")
# Short ref: group/subgroup/project!123 (no host -> DEFAULT_HOST, or KANBAN_GITLAB_HOST)
_SHORT_RE = re.compile(r"^([\w.-]+(?:/[\w.-]+)*)!([0-9]+)$")


def default_host():
    return environ.get("KANBAN_GITLAB_HOST") or DEFAULT_HOST


def parse_mr_ref(ref):
    """Return (host, project_path, iid) for a stored MR link ref this module
    can query, or None (e.g. a GitHub PR ref, or a plain non-MR link)."""
    ref = (ref or "").strip()
    m = _URL_RE.match(ref)
    if m:
        return m.group(1), m.group(2), int(m.group(3))
    m = _SHORT_RE.match(ref)
    if m:
        return default_host(), m.group(1), int(m.group(2))
    return None


_GLAB_TOKEN_LINE_RE = re.compile(r"Token[^:\n]*:\s*(\S+)")


def token(runner=None):
    """KANBAN_GITLAB_TOKEN env if *set* (even empty — that explicitly disables
    the glab fallback, e.g. to force mr-sync off regardless of the host's own
    glab login), else `glab auth status --show-token` (glab has no plain
    `glab auth token` subcommand), else None. Never persisted or logged by
    this module or any caller — treat the return value the same way.
    `runner` (defaults to subprocess.run) is injectable for tests."""
    if "KANBAN_GITLAB_TOKEN" in environ:
        t = environ["KANBAN_GITLAB_TOKEN"].strip()
        return t or None
    run = runner or subprocess.run
    try:
        r = run(["glab", "auth", "status", "--show-token"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    # glab prints the "Token found ..." line to stderr, not stdout — check both
    # so this doesn't silently regress if a future glab version swaps that.
    m = _GLAB_TOKEN_LINE_RE.search((r.stderr or "") + "\n" + (r.stdout or ""))
    return m.group(1) if m else None


def _http_get(url, tok, timeout=10):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https scheme built above)
        return json.loads(resp.read())


def fetch_mr_state(host, project_path, iid, tok, *, http=None):
    """{"state": "opened"|"merged"|"closed", "pipeline_status": str} for one
    MR, or None if the lookup couldn't be completed (no token, network error,
    404, ...) — callers must treat None as "skip", never as "clear"."""
    if not tok:
        return None
    if host.lower() != default_host().lower():
        return None  # the token belongs to one GitLab: a host named in a task link must never receive it
    if "/" not in project_path:
        return None  # `be-app!1` on a board that links no such repository: always a 404, do not spend a request
    http = http or _http_get
    encoded_path = urllib.parse.quote(project_path, safe="")
    url = f"https://{host}/api/v4/projects/{encoded_path}/merge_requests/{iid}"
    try:
        data = http(url, tok)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    pipeline = data.get("head_pipeline") or data.get("pipeline") or {}
    status = (pipeline.get("status") or "") if isinstance(pipeline, dict) else ""
    detail = ""
    if status == "failed" and isinstance(pipeline, dict) and pipeline.get("id"):
        detail = _failed_job_detail(host, encoded_path, pipeline["id"], tok, http)
    return {
        "state": data.get("state") or "",
        "pipeline_status": status,
        "pipeline_detail": detail,
    }


def _failed_job_detail(host, encoded_path, pipeline_id, tok, http):
    """The first failed job of a pipeline as JOB: REASON (or just JOB), or '' when it cannot be read.
    Only called for a failed pipeline; a failure here never sinks the MR state itself."""
    url = f"https://{host}/api/v4/projects/{encoded_path}/pipelines/{pipeline_id}/jobs"
    try:
        jobs = http(url, tok)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return ""
    if not isinstance(jobs, list):
        return ""
    for job in jobs:
        if isinstance(job, dict) and job.get("status") == "failed":
            reason = job.get("failure_reason") or ""
            name = job.get("name") or "job"
            return f"{name}: {reason}" if reason else name
    return ""

"""Connect a board to GitHub through a GitHub App: OAuth, repository list, recent pull requests. Stdlib only.

An operator registers one GitHub App (read-only: pull requests, checks, actions) whose webhook points at
`/hooks/github`, and sets KANBAN_GITHUB_APP_SLUG, KANBAN_GITHUB_CLIENT_ID, KANBAN_GITHUB_CLIENT_SECRET and
KANBAN_WEBHOOK_GITHUB_SECRET. Repository owners install the App on the repositories it may see; events then arrive
by themselves, so nothing is created or deleted on GitHub when a repository is linked.

Only the token of the connecting user is used, never one of the App itself: no private key is needed, and the list
holds exactly what both the user and the App can access. The token is kept as in connect.py. github.com only.
"""

import base64
import time
from datetime import datetime

from agent_kanban import config
from agent_kanban.auth import oidc
from agent_kanban.integrations.connect import (
    IMPORT_DAYS,
    IMPORT_PAGES,
    PAGE,
    ConnectError,
    NoAccess,
    checked,
    http,
)

LABEL = "GitHub"
WEB = "https://github.com"
API = "https://api.github.com"
MAX_LIST_REQUESTS = 20  # of 100 repositories, over all installations


def _setting(key, env):
    return config.setting("github", key, "", env=env, cast=str).strip()


def provider():
    """The configured GitHub App, or None. Without the webhook secret every event would be refused, so an App
    without one does not count as configured."""
    from agent_kanban.integrations import webhooks

    cid = _setting("client_id", "KANBAN_GITHUB_CLIENT_ID")
    secret = _setting("client_secret", "KANBAN_GITHUB_CLIENT_SECRET")
    if not (cid and secret and _setting("app_slug", "KANBAN_GITHUB_APP_SLUG") and webhooks.secret("github")):
        return None
    return oidc.Provider(
        name="github",
        label=LABEL,
        issuer=WEB,
        authorize_url=WEB + "/login/oauth/authorize",
        token_url=WEB + "/login/oauth/access_token",
        userinfo_url="",
        logout_url="",
        client_id=cid,
        client_secret=secret,
        scopes="",  # a GitHub App has permissions instead
        claim_email="",
        claim_name="",
        claim_email_verified="",
        trust_email=False,
    )


def install_url():
    """Where a user picks the repositories the App may see."""
    return f"{WEB}/apps/{_setting('app_slug', 'KANBAN_GITHUB_APP_SLUG')}/installations/new"


def revoke(token):
    prov = provider()
    if prov:
        basic = base64.b64encode(f"{prov.client_id}:{prov.client_secret}".encode()).decode()
        url = f"{API}/applications/{prov.client_id}/token"
        http(LABEL, "DELETE", url, "Basic " + basic, {"access_token": token})


def _get(path, token, **params):
    return checked(LABEL, API + path, token, params)


def _repositories(token):
    """The repositories both the App and the user can access, where the user can write."""
    try:
        budget = MAX_LIST_REQUESTS
        for inst in _get("/user/installations", token, per_page=100)["installations"]:
            page = 1
            while budget > 0:
                budget -= 1
                try:
                    path = f"/user/installations/{int(inst['id'])}/repositories"
                    batch = _get(path, token, per_page=100, page=page)["repositories"]
                except NoAccess:  # suspended, or the organization wants single sign-on first
                    break
                yield from (r for r in batch if r["permissions"].get("push") and not r.get("archived"))
                if len(batch) < 100:
                    break
                page += 1
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        if isinstance(e, ConnectError):
            raise
        raise ConnectError("GitHub answered something unexpected.") from None


def _project(r):
    return {"id": r["id"], "path": r["full_name"], "url": r["html_url"]}


def list_projects(token, query=""):
    """Repositories the user can add, most recently pushed first."""
    query = query.lower()
    hits = [r for r in _repositories(token) if query in r["full_name"].lower()]
    hits.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    return [_project(r) for r in hits[:PAGE]]


def get_project(token, project_id):
    """Looked up in the list, not by id: a public repository can be read without the App being installed on it."""
    for r in _repositories(token):
        if r["id"] == project_id:
            return _project(r)
    raise ConnectError("Install the GitHub App on that repository first. You also need write access to it.")


def recent_mrs(token, project):
    """Pull requests updated in the last IMPORT_DAYS days, as core.repos.import_mrs takes them."""
    since, out = time.time() - IMPORT_DAYS * 86400, []
    for page in range(1, IMPORT_PAGES + 1):
        data = _get(
            f"/repos/{project['path']}/pulls",
            token,
            state="all",
            sort="updated",
            direction="desc",
            per_page=100,
            page=page,
        )
        if not isinstance(data, list):
            raise ConnectError("GitHub answered something unexpected.")
        for pr in data:
            try:
                at = datetime.fromisoformat(pr["updated_at"]).timestamp()
                if at < since:
                    return out
                state = "merged" if pr.get("merged_at") else {"open": "opened", "closed": "closed"}[pr["state"]]
                out.append(
                    {"number": int(pr["number"]), "state": state, "state_at": at, "head_sha": pr["head"]["sha"] or ""}
                )
            except (KeyError, TypeError, ValueError):
                continue
        if len(data) < 100:
            break
    return out

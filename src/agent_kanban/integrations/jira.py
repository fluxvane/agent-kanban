"""Atlassian OAuth 2.0 (3LO) + Jira Cloud REST v3 client. Stdlib only, no DB access.

The single place that talks to Atlassian. Every network function takes `http=` (keyword) so tests inject a
fake transport with the signature

    http(method, url, headers, body) -> (status: int, headers: {lower-name: value}, body: bytes)

`body` is the request body as bytes (or None). The transport raises `OSError` / `urllib.error.URLError` (or
`http.client.HTTPException`) for network failures; an HTTP error status is RETURNED, not raised.

Endpoints used (shapes follow Atlassian's public docs and have not been verified against a live site, so the
first real connect is the verification):

- `https://auth.atlassian.com/authorize` (audience=api.atlassian.com, prompt=consent, PKCE S256)
- `POST https://auth.atlassian.com/oauth/token` (JSON body; authorization_code and refresh_token grants;
  refresh tokens rotate: each refresh answers a NEW refresh token and the old one dies)
- `POST https://auth.atlassian.com/oauth/revoke`
- `GET https://api.atlassian.com/oauth/token/accessible-resources` (a JSON list of sites)
- `https://api.atlassian.com/ex/jira/{cloudId}/rest/api/3/...`: project search, project statuses, issue,
  issue transitions (GET + POST by transition id), issue comment (ADF body)

Security properties, on purpose:
- Errors are `JiraError(code)` with a short FIXED code (`http_<n>`, `unreachable`, `too_large`, `not_json`,
  `shape`, `invalid_grant`, `rate_limited`); nothing Atlassian says is carried into the exception.
- Tokens and response bodies are never logged; nothing here logs at all.
- Redirects are never followed (a 3xx surfaces as `http_3xx`), 10 s timeout, responses capped at 1 MiB.
- Issue keys, project keys, cloud ids and transition ids are validated BEFORE any request (`ValueError`), so
  user input never shapes a URL path beyond those patterns.
"""

import http.client as _httpclient
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from agent_kanban import config
from agent_kanban.auth import oidc

AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"
REVOKE_URL = "https://auth.atlassian.com/oauth/revoke"
RESOURCES_URL = "https://api.atlassian.com/oauth/token/accessible-resources"
API_BASE = "https://api.atlassian.com/ex/jira"
AUDIENCE = "api.atlassian.com"
SCOPES = "read:jira-work write:jira-work offline_access"
CALLBACK_PATH = "/auth/jira/callback"

HTTP_TIMEOUT_SECS = 10
MAX_RESPONSE_BYTES = 1 << 20
MAX_PROJECT_PAGES = 20  # 20 x 50 = 1000 projects, more than any picker needs
PROJECT_PAGE_SIZE = 50
MAX_TEXT_CHARS = 64 * 1024  # plain-text description cap
MAX_ADF_DEPTH = 32
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600

ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,9}-[0-9]{1,9}$")
PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,9}$")
CLOUD_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
TRANSITION_ID_RE = re.compile(r"^[0-9]{1,10}$")


class JiraError(Exception):
    """An Atlassian call failed. `code` is a short fixed token (never remote text), safe to log and store.
    `retry_after` (seconds) is set for `rate_limited`."""

    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


# --- settings --------------------------------------------------------------------------------


def client_id():
    return str(config.setting("jira", "client_id", "", env="KANBAN_JIRA_CLIENT_ID", cast=str) or "").strip()


def client_secret():
    return str(config.setting("jira", "client_secret", "", env="KANBAN_JIRA_CLIENT_SECRET", cast=str) or "").strip()


def configured():
    """True when the Atlassian OAuth app is configured (client id AND secret). Encryption keys are checked
    separately (`secretbox.enabled()`)."""
    return bool(client_id() and client_secret())


def redirect_uri():
    """`{KANBAN_PUBLIC_URL}/auth/jira/callback`. Same validation as the login redirect (https, http only for
    loopback, no path); raises ValueError with an operator-facing message otherwise."""
    oidc.redirect_uri()  # validates KANBAN_PUBLIC_URL, raises ValueError
    return config.public_url() + CALLBACK_PATH


# --- validation ------------------------------------------------------------------------------


def valid_issue_key(key):
    return isinstance(key, str) and bool(ISSUE_KEY_RE.fullmatch(key))


def valid_project_key(key):
    return isinstance(key, str) and bool(PROJECT_KEY_RE.fullmatch(key))


def valid_cloud_id(cloud_id):
    return isinstance(cloud_id, str) and bool(CLOUD_ID_RE.fullmatch(cloud_id))


def _check_issue_key(key):
    if not valid_issue_key(key):
        raise ValueError("invalid Jira issue key")
    return key


def _check_project_key(key):
    if not valid_project_key(key):
        raise ValueError("invalid Jira project key")
    return key


def _check_cloud_id(cloud_id):
    if not valid_cloud_id(cloud_id):
        raise ValueError("invalid Jira cloud id")
    return cloud_id


def _check_token(token):
    if not isinstance(token, str) or not token or any(ch in token for ch in "\r\n\x00 "):
        raise ValueError("invalid token")
    return token


# --- transport -------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx surfaces as HTTPError: a bearer/secret must not follow a redirect elsewhere


_opener = urllib.request.build_opener(_NoRedirect)


def _default_http(method, url, headers, body):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=HTTP_TIMEOUT_SECS) as r:
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            return r.status, hdrs, r.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        try:
            raw = e.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, _httpclient.HTTPException):
            raw = b""
        finally:
            e.close()
        return e.code, hdrs, raw or b""


def _retry_after(headers):
    v = str((headers or {}).get("retry-after") or "").strip()
    if v.isdigit():
        return max(1, min(int(v), MAX_RETRY_AFTER))
    return DEFAULT_RETRY_AFTER  # absent or an HTTP-date: a fixed, conservative wait


def _send(method, url, *, token=None, json_body=None, expect="json", oauth=False, http=None):
    """One request. Returns parsed JSON (`expect="json"`) or None (`expect="none"`). Raises JiraError."""
    headers = {"Accept": "application/json", "User-Agent": "agent-kanban"}
    if token is not None:
        headers["Authorization"] = "Bearer " + _check_token(token)
    body = None
    if json_body is not None:
        body = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    transport = http or _default_http
    try:
        status, resp_headers, raw = transport(method, url, headers, body)
    except (urllib.error.URLError, OSError, ValueError, _httpclient.HTTPException):
        raise JiraError("unreachable") from None
    raw = raw or b""
    if status == 429:
        raise JiraError("rate_limited", retry_after=_retry_after(resp_headers))
    if not 200 <= status < 300:
        if oauth and 400 <= status < 500 and _oauth_error(raw) == "invalid_grant":
            raise JiraError("invalid_grant")
        raise JiraError(f"http_{int(status)}")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise JiraError("too_large")
    if expect == "none":
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: a deeply nested body
        raise JiraError("not_json") from None


def _oauth_error(raw):
    """The RFC 6749 `error` field of a token-endpoint error body, or ''."""
    if len(raw) > MAX_RESPONSE_BYTES:
        return ""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    return err if isinstance(err, str) else ""


def _api(cloud_id, path):
    return f"{API_BASE}/{_check_cloud_id(cloud_id)}/rest/api/3/{path}"


def _q(value):
    return urllib.parse.quote(value, safe="")


# --- OAuth -----------------------------------------------------------------------------------


def authorize_url(state, challenge):
    """The Atlassian consent URL (3LO, PKCE S256, refresh token via `offline_access`)."""
    q = urllib.parse.urlencode(
        {
            "audience": AUDIENCE,
            "client_id": client_id(),
            "scope": SCOPES,
            "redirect_uri": redirect_uri(),
            "state": state,
            "response_type": "code",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTHORIZE_URL}?{q}"


def _tokens(data, previous_refresh=None):
    """{access_token, refresh_token, expires_in, scope} from a token response. Raises JiraError("shape")."""
    if not isinstance(data, dict):
        raise JiraError("shape")
    at = data.get("access_token")
    rt = data.get("refresh_token") or previous_refresh
    if not isinstance(at, str) or not at or not isinstance(rt, str) or not rt:
        raise JiraError("shape")
    if str(data.get("token_type", "Bearer")).lower() != "bearer":
        raise JiraError("shape")
    exp = data.get("expires_in")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= 0:
        exp = 3600
    scope = data.get("scope") if isinstance(data.get("scope"), str) else ""
    return {"access_token": at, "refresh_token": rt, "expires_in": int(exp), "scope": scope}


def exchange(code, verifier, *, http=None):
    """Swap an authorization code for tokens. Returns {access_token, refresh_token, expires_in, scope}."""
    if not isinstance(code, str) or not code or not isinstance(verifier, str) or not verifier:
        raise ValueError("invalid authorization code")
    body = {
        "grant_type": "authorization_code",
        "client_id": client_id(),
        "client_secret": client_secret(),
        "code": code,
        "redirect_uri": redirect_uri(),
        "code_verifier": verifier,
    }
    return _tokens(_send("POST", TOKEN_URL, json_body=body, oauth=True, http=http))


def refresh(refresh_token, *, http=None):
    """New tokens for a refresh token. Atlassian ROTATES refresh tokens: the answer carries a new one and the
    old one stops working, so the caller must store the new pair before anyone else refreshes (jira_accounts does
    this under a row lock). A dead refresh token raises JiraError("invalid_grant")."""
    _check_token(refresh_token)
    body = {
        "grant_type": "refresh_token",
        "client_id": client_id(),
        "client_secret": client_secret(),
        "refresh_token": refresh_token,
    }
    return _tokens(_send("POST", TOKEN_URL, json_body=body, oauth=True, http=http), previous_refresh=refresh_token)


def revoke(refresh_token, *, http=None):
    """Revoke a refresh token (best effort for the caller; still raises JiraError on failure)."""
    _check_token(refresh_token)
    body = {"token": refresh_token, "client_id": client_id(), "client_secret": client_secret()}
    _send("POST", REVOKE_URL, json_body=body, expect="none", oauth=True, http=http)


def accessible_resources(at, *, http=None):
    """Sites the token can reach: [{cloud_id, url, name, scopes}] (entries with a bad id/url are dropped)."""
    data = _send("GET", RESOURCES_URL, token=at, http=http)
    if not isinstance(data, list):
        raise JiraError("shape")
    out = []
    for site in data:
        if not isinstance(site, dict):
            continue
        cid, url = site.get("id"), site.get("url")
        if not valid_cloud_id(cid) or not isinstance(url, str) or not url.startswith("https://"):
            continue
        scopes = site.get("scopes")
        out.append(
            {
                "cloud_id": cid,
                "url": url.rstrip("/"),
                "name": str(site.get("name") or "")[:200],
                "scopes": [s for s in scopes if isinstance(s, str)] if isinstance(scopes, list) else [],
            }
        )
    return out


# --- Jira REST v3 ----------------------------------------------------------------------------


def projects(at, cloud_id, *, http=None):
    """Projects visible to the token: [{id, key, name}], paged through `/project/search`."""
    _check_cloud_id(cloud_id)
    out, start = [], 0
    for _ in range(MAX_PROJECT_PAGES):
        q = urllib.parse.urlencode({"startAt": start, "maxResults": PROJECT_PAGE_SIZE, "orderBy": "key"})
        data = _send("GET", _api(cloud_id, f"project/search?{q}"), token=at, http=http)
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(values, list):
            raise JiraError("shape")
        for p in values:
            if isinstance(p, dict) and valid_project_key(p.get("key")):
                out.append({"id": str(p.get("id") or ""), "key": p["key"], "name": str(p.get("name") or "")[:200]})
        if data.get("isLast") is not False or not values:
            break
        start += len(values)
    return out


def statuses(at, cloud_id, project_key, *, http=None):
    """The project's statuses, unioned by status id across issue types: [{id, name, category}]."""
    _check_cloud_id(cloud_id)
    _check_project_key(project_key)
    data = _send("GET", _api(cloud_id, f"project/{_q(project_key)}/statuses"), token=at, http=http)
    if not isinstance(data, list):
        raise JiraError("shape")
    seen, out = set(), []
    for itype in data:
        sts = itype.get("statuses") if isinstance(itype, dict) else None
        if not isinstance(sts, list):
            continue
        for s in sts:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            cat = s.get("statusCategory")
            out.append(
                {
                    "id": sid,
                    "name": str(s.get("name") or "")[:200],
                    "category": str(cat.get("key") or "") if isinstance(cat, dict) else "",
                }
            )
    return out


def issue(at, cloud_id, key, *, site_url=None, http=None):
    """{key, summary, description (plain text), status: {id, name}, issuetype, url}. `url` is
    `<site_url>/browse/<key>` when `site_url` (from the account's site) is given, else None."""
    _check_cloud_id(cloud_id)
    _check_issue_key(key)
    q = urllib.parse.urlencode({"fields": "summary,description,status,issuetype"})
    data = _send("GET", _api(cloud_id, f"issue/{_q(key)}?{q}"), token=at, http=http)
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        raise JiraError("shape")
    status = fields.get("status") if isinstance(fields.get("status"), dict) else {}
    itype = fields.get("issuetype") if isinstance(fields.get("issuetype"), dict) else {}
    real_key = data.get("key") if valid_issue_key(data.get("key")) else key
    return {
        "key": real_key,
        "summary": str(fields.get("summary") or "")[:1000],
        "description": adf_to_text(fields.get("description")),
        "status": {"id": str(status.get("id") or ""), "name": str(status.get("name") or "")},
        "issuetype": str(itype.get("name") or ""),
        "url": f"{site_url.rstrip('/')}/browse/{real_key}" if site_url else None,
    }


def transitions(at, cloud_id, key, *, http=None):
    """Transitions available on the issue now: [{id, name, to: {id, name}}]."""
    _check_cloud_id(cloud_id)
    _check_issue_key(key)
    data = _send("GET", _api(cloud_id, f"issue/{_q(key)}/transitions"), token=at, http=http)
    items = data.get("transitions") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise JiraError("shape")
    out = []
    for t in items:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        to = t.get("to") if isinstance(t.get("to"), dict) else {}
        out.append(
            {
                "id": str(t["id"]),
                "name": str(t.get("name") or ""),
                "to": {"id": str(to.get("id") or ""), "name": str(to.get("name") or "")},
            }
        )
    return out


def transition(at, cloud_id, key, transition_id, *, http=None):
    """Apply a transition (`POST .../transitions`, 204 No Content)."""
    _check_cloud_id(cloud_id)
    _check_issue_key(key)
    tid = str(transition_id)
    if not TRANSITION_ID_RE.fullmatch(tid):
        raise ValueError("invalid Jira transition id")
    body = {"transition": {"id": tid}}
    _send("POST", _api(cloud_id, f"issue/{_q(key)}/transitions"), token=at, json_body=body, expect="none", http=http)


def comment(at, cloud_id, key, text, links=(), *, http=None):
    """Add a comment (ADF body built from `text` and `links`). Returns the new comment id ('' if absent).
    `links` items are URLs or `(label, url)` pairs; only http(s) URLs become links."""
    _check_cloud_id(cloud_id)
    _check_issue_key(key)
    body = {"body": text_to_adf(text, links)}
    data = _send("POST", _api(cloud_id, f"issue/{_q(key)}/comment"), token=at, json_body=body, http=http)
    if not isinstance(data, dict):
        raise JiraError("shape")
    return str(data.get("id") or "")


# --- ADF (Atlassian Document Format) ---------------------------------------------------------

_BLOCKS = {
    "paragraph",
    "heading",
    "blockquote",
    "codeBlock",
    "listItem",
    "bulletList",
    "orderedList",
    "panel",
    "rule",
    "table",
    "tableRow",
    "mediaSingle",
    "mediaGroup",
    "taskItem",
    "decisionItem",
}


def adf_to_text(node):
    """Plain text from an ADF document (or a plain string, as API v2 answers). Unknown nodes contribute their
    children's text; output is capped at MAX_TEXT_CHARS."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node[:MAX_TEXT_CHARS]
    parts = []
    _walk(node, parts, 0)
    text = "".join(parts)
    lines = [ln.rstrip() for ln in text.split("\n")]
    out, blank = [], 0
    for ln in lines:  # collapse runs of blank lines to one
        blank = blank + 1 if not ln else 0
        if blank <= 1:
            out.append(ln)
    return "\n".join(out).strip()[:MAX_TEXT_CHARS]


def _walk(node, parts, depth):
    if depth > MAX_ADF_DEPTH or not isinstance(node, dict):
        return
    t = node.get("type")
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    if t == "text":
        parts.append(str(node.get("text") or ""))
        return
    if t == "hardBreak":
        parts.append("\n")
        return
    if t == "mention":
        parts.append(str(attrs.get("text") or ""))
        return
    if t == "emoji":
        parts.append(str(attrs.get("text") or attrs.get("shortName") or ""))
        return
    if t in ("inlineCard", "blockCard"):
        parts.append(str(attrs.get("url") or ""))
        return
    if t == "listItem":
        parts.append("- ")
    content = node.get("content")
    if isinstance(content, list):
        for child in content:
            _walk(child, parts, depth + 1)
    if t in _BLOCKS:
        parts.append("\n")


def _text_node(text, href=None):
    node = {"type": "text", "text": text}
    if href:
        node["marks"] = [{"type": "link", "attrs": {"href": href}}]
    return node


def text_to_adf(text, links=()):
    """An ADF doc: one paragraph per non-empty line of `text`, then one paragraph per link."""
    content = []
    for line in str(text or "").splitlines():
        if line.strip():
            content.append({"type": "paragraph", "content": [_text_node(line)]})
    for item in links or ():
        if isinstance(item, (tuple, list)) and len(item) == 2:
            label, url = str(item[0] or ""), str(item[1] or "")
        else:
            label = url = str(item or "")
        if not url.startswith(("https://", "http://")):
            continue
        content.append({"type": "paragraph", "content": [_text_node(label or url, href=url)]})
    if not content:
        content.append({"type": "paragraph", "content": []})
    return {"type": "doc", "version": 1, "content": content}

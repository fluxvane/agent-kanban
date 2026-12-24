"""OAuth2 authorization-code login against a configured identity provider.

Stdlib only. Providers are DATA: `[auth.providers.<name>]` in config.toml, any key overridable with
`KANBAN_OAUTH_<NAME>_<KEY>` (NAME upper-cased, '-' -> '_'). A second IdP is one more table, no code.

    [auth.providers.acme]
    label         = "Acme SSO"                   # button text (default: the name)
    issuer        = "https://iam.example.com"    # identity namespace: (issuer, sub) is the account key
    authorize_url = "https://iam.example.com/connect/authorize"
    token_url     = "https://iam.example.com/connect/token"
    userinfo_url  = "https://iam.example.com/connect/userinfo"
    logout_url    = "https://iam.example.com/connect/logout"      # optional (IdP end-session)
    client_id     = "..."                         # normally KANBAN_OAUTH_ACME_CLIENT_ID
    client_secret = "..."                         # normally KANBAN_OAUTH_ACME_CLIENT_SECRET (env / secret store)
    scopes        = "openid profile email"        # string or list
    claim_email = "email"  claim_name = "name"    # userinfo claim names (defaults shown)
    claim_email_verified = true | "email_verified"  # which claim says the email is verified (default: none)
    trust_email = false                           # true: every email this IdP returns counts as verified

Security properties, on purpose:
- PKCE S256 on every flow, 256-bit single-use `state`, confidential client (`client_secret_post`).
- The IdP's tokens are used ONCE, in memory: the code is exchanged, `/userinfo` is called with the access
  token, and both are dropped. We never store them. The authenticated identity is whatever `/userinfo`
  returns over TLS from the configured URL; the access token is never parsed or verified (it may be a
  plain JWT or an encrypted JWE, and stdlib has no RSA).
- `id_token` is IGNORED even when returned: trusting it would need signature verification (RSA, not in
  stdlib), and decoding it without verification proves nothing. `nonce` is still sent so a conforming IdP
  binds it into the ID token, but we have no use for it.
- Endpoints must be https (http only for loopback hosts, i.e. development and tests); redirects from the
  IdP's endpoints are not followed; 10 s timeout; response bodies are size-capped.
- Email verification policy: see `Provider.email_verified_in` and `profile()`.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from agent_kanban import config
from agent_kanban.auth.sessions import is_loopback_url

DEFAULT_SCOPES = "openid profile email"
HTTP_TIMEOUT_SECS = 10
MAX_RESPONSE_BYTES = 1 << 20
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_ENV_PREFIX = "KANBAN_OAUTH_"
_STR_KEYS = (
    "label",
    "issuer",
    "authorize_url",
    "token_url",
    "userinfo_url",
    "logout_url",
    "client_id",
    "client_secret",
    "scopes",
    "claim_email",
    "claim_name",
)
_REQUIRED = ("issuer", "authorize_url", "token_url", "userinfo_url", "client_id", "client_secret")
_URL_KEYS = ("authorize_url", "token_url", "userinfo_url", "logout_url")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class LoginError(Exception):
    """A login step failed. `code` is a short fixed token (never remote text) that is safe to log."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    issuer: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    logout_url: str
    client_id: str
    client_secret: str = field(repr=False)
    scopes: str
    claim_email: str
    claim_name: str
    claim_email_verified: str  # claim name, or "" = this IdP's email_verified is not consulted
    trust_email: bool

    def email_verified_in(self, claims):
        """Email-verification policy. An email is VERIFIED only if the operator said this IdP's emails can be
        relied on: `trust_email = true`, or `claim_email_verified` names a claim that is boolean true (or the
        string "true") in `/userinfo`. With neither configured the email is never verified, so it is
        displayed but never used to link to an existing account or to claim an invitation."""
        if self.trust_email:
            return True
        if not self.claim_email_verified:
            return False
        v = claims.get(self.claim_email_verified)
        return v is True or (isinstance(v, str) and v.strip().lower() == "true")

    def profile(self, claims):
        """(subject, email, email_verified, name) from a `/userinfo` object. Raises LoginError when `sub` is
        missing. The email is returned as the IdP states it; `email_verified` says whether it may be trusted."""
        if not isinstance(claims, dict):
            raise LoginError("userinfo_shape")
        sub = claims.get("sub")
        if isinstance(sub, int) and not isinstance(sub, bool):
            sub = str(sub)
        if not isinstance(sub, str) or not sub.strip() or len(sub) > 255:
            raise LoginError("userinfo_no_subject")
        raw_email = claims.get(self.claim_email)
        email = raw_email.strip() if isinstance(raw_email, str) else ""
        if len(email) > 254 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in email):
            email = ""
        name = ""
        for key in (self.claim_name, "name", "preferred_username"):
            v = claims.get(key)
            if isinstance(v, str) and v.strip():
                name = " ".join(v.split())[:200]
                break
        return sub.strip(), email, bool(email) and self.email_verified_in(claims), name

    def authorize_redirect(self, redirect_uri, state, nonce, code_challenge):
        q = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "scope": self.scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        sep = "&" if "?" in self.authorize_url else "?"
        return f"{self.authorize_url}{sep}{q}"

    def end_session_url(self, post_logout_redirect_uri):
        """The IdP end-session URL to send the browser to after our own logout, or None."""
        if not self.logout_url:
            return None
        q = urllib.parse.urlencode({"client_id": self.client_id, "post_logout_redirect_uri": post_logout_redirect_uri})
        sep = "&" if "?" in self.logout_url else "?"
        return f"{self.logout_url}{sep}{q}"


def _env_key(name, key):
    return f"{_ENV_PREFIX}{name.upper().replace('-', '_')}_{key.upper()}"


def _discover():
    """Provider tables from config.toml plus providers declared only through env (KANBAN_OAUTH_<NAME>_AUTHORIZE_URL)."""
    raw = config.load().get("auth", {}).get("providers", {})
    tables = {str(n).lower(): t for n, t in raw.items() if isinstance(t, dict)} if isinstance(raw, dict) else {}
    for var in os.environ:
        m = re.fullmatch(_ENV_PREFIX + r"([A-Z][A-Z0-9_]*)_AUTHORIZE_URL", var)
        if m:
            tables.setdefault(m.group(1).lower(), {})
    return tables


def _build(name, table):
    def get(key, default=""):
        v = os.environ.get(_env_key(name, key))
        if v is None or v == "":
            v = table.get(key, default)
        return default if v is None else v

    vals = {k: str(get(k)).strip() for k in _STR_KEYS if k != "scopes"}
    scopes = get("scopes", DEFAULT_SCOPES)
    vals["scopes"] = " ".join(scopes) if isinstance(scopes, (list, tuple)) else " ".join(str(scopes).split())
    vals["scopes"] = vals["scopes"] or DEFAULT_SCOPES
    if any(not vals[k] for k in _REQUIRED):
        return None
    for k in _URL_KEYS:
        u = vals[k]
        if u and not (u.startswith("https://") or (u.startswith("http://") and is_loopback_url(u))):
            return None  # an http endpoint outside loopback would send the client secret / bearer in clear
    cev = get("claim_email_verified", "")
    if cev is True:
        cev = "email_verified"  # `claim_email_verified = true`: use the standard claim
    elif cev is False:
        cev = ""
    else:
        cev = str(cev).strip()
        if cev.lower() in _TRUE:
            cev = "email_verified"
        elif cev.lower() in _FALSE:
            cev = ""
    trust = get("trust_email", False)
    return Provider(
        name=name,
        label=vals["label"] or name,
        issuer=vals["issuer"],
        authorize_url=vals["authorize_url"],
        token_url=vals["token_url"],
        userinfo_url=vals["userinfo_url"],
        logout_url=vals["logout_url"],
        client_id=vals["client_id"],
        client_secret=vals["client_secret"],
        scopes=vals["scopes"],
        claim_email=vals["claim_email"] or "email",
        claim_name=vals["claim_name"] or "name",
        claim_email_verified=cev,
        trust_email=trust is True or str(trust).strip().lower() in _TRUE,
    )


def providers():
    """{name: Provider} for every COMPLETE provider definition (re-read on every call, so config changes and
    test env apply at once). Incomplete or insecure definitions are simply not offered."""
    out = {}
    for name, table in sorted(_discover().items()):
        if _NAME_RE.match(name):
            p = _build(name, table)
            if p:
                out[name] = p
    return out


def pick(name):
    """The provider named `name`; with no name, the only one configured. None if absent or ambiguous."""
    found = providers()
    if name:
        return found.get(str(name).lower())
    return next(iter(found.values())) if len(found) == 1 else None


def redirect_uri(path="/auth/callback"):
    """`{KANBAN_PUBLIC_URL}/auth/callback` (or another callback `path`). Raises ValueError (clear, operator-facing) when PUBLIC_URL is
    unset or unusable for a login (http is accepted for loopback only)."""
    pub = config.public_url()
    if not pub:
        raise ValueError("KANBAN_PUBLIC_URL is not set: OAuth login needs it to build the redirect URI")
    p = urllib.parse.urlsplit(pub)
    if p.scheme not in ("http", "https") or not p.hostname or p.path not in ("", "/") or p.query or p.fragment:
        raise ValueError("KANBAN_PUBLIC_URL must look like https://host[:port] (no path)")
    if p.scheme == "http" and not is_loopback_url(pub):
        raise ValueError("KANBAN_PUBLIC_URL must be https (http is accepted only for 127.0.0.1/localhost)")
    return pub.rstrip("/") + path


# --- PKCE + randomness -----------------------------------------------------------------------


def new_secret():
    """256 bits, URL-safe (state, nonce, PKCE verifier, browser binder)."""
    return secrets.token_urlsafe(32)


def code_challenge(verifier):
    """PKCE S256: BASE64URL(SHA256(verifier)) without padding (RFC 7636)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def sha256_hex(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# --- calls to the IdP ------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx surfaces as HTTPError: the secret/bearer must not follow a redirect elsewhere


_opener = urllib.request.build_opener(_NoRedirect)


def _call(req, step):
    # Some CDNs/WAFs in front of an IdP answer 403 to the default
    # Python-urllib User-Agent, so the code exchange would never reach the IdP.
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", "agent-kanban")
    try:
        with _opener.open(req, timeout=HTTP_TIMEOUT_SECS) as r:
            raw = r.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        e.close()
        raise LoginError(f"{step}_http_{e.code}") from None
    except (urllib.error.URLError, OSError, ValueError):
        raise LoginError(f"{step}_unreachable") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LoginError(f"{step}_too_large")
    try:
        data = json.loads(raw)
    except ValueError:
        raise LoginError(f"{step}_not_json") from None
    if not isinstance(data, dict):
        raise LoginError(f"{step}_shape")
    return data


def exchange_code(provider, code, verifier, redirect):
    """Swap the authorization code for an access token (`client_secret_post`, PKCE verifier). Returns the
    access token string. Raises LoginError; nothing the IdP says is carried in the exception."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "client_id": provider.client_id,
            "client_secret": provider.client_secret,
            "code_verifier": verifier,
        }
    ).encode("ascii")
    req = urllib.request.Request(
        provider.token_url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    data = _call(req, "token")
    token = data.get("access_token")
    if not isinstance(token, str) or not token or str(data.get("token_type", "bearer")).lower() != "bearer":
        raise LoginError("token_no_access_token")
    return token  # id_token / refresh_token in `data` are deliberately ignored and dropped


def _userinfo_claims(data):
    """Some IdPs/gateways wrap OIDC claims in ``{status, message, data, _metadata}``. A flat userinfo object is used as-is."""
    if isinstance(data, dict) and "sub" not in data:
        inner = data.get("data")
        if isinstance(inner, dict) and "sub" in inner:
            return inner
    return data


def fetch_userinfo(provider, access_token):
    """The `/userinfo` claims for `access_token` (the only authentication of the user we rely on)."""
    req = urllib.request.Request(
        provider.userinfo_url,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    return _userinfo_claims(_call(req, "userinfo"))

"""Configuration: KANBAN_HOME, config.toml, env vars. Stdlib only.

Priority for every setting: env var > config.toml > default.
"""

import os
import tomllib
import urllib.parse

_LOAD_CACHE = {}  # path -> (mtime_ns, size, parsed dict)


def home():
    return os.path.expanduser(os.environ.get("KANBAN_HOME") or "~/.agent-kanban")


def database_url():
    """KANBAN_DATABASE_URL env > [storage] database_url in config.toml > None.
    Resolved on every call, never cached, so it can change per process. The URL
    may carry a password: callers must never print it (see db.describe())."""
    env = os.environ.get("KANBAN_DATABASE_URL")
    if env:
        return env
    configured = load().get("storage", {}).get("database_url")
    return str(configured) if configured else None


def public_url():
    """`KANBAN_PUBLIC_URL` / `[server] public_url` (e.g. https://kanban.example.com), without a trailing
    slash, or None. It decides the OAuth redirect URI and the cookie `Secure` flag."""
    v = setting("server", "public_url", None, env="KANBAN_PUBLIC_URL", cast=str)
    return (str(v).strip().rstrip("/") or None) if v else None


def home_link():
    """`KANBAN_HOME_URL` / `[server] home_url` and `KANBAN_HOME_LABEL` / `[server] home_label`: the operator's own
    site, linked from the sign-in screen and the sidebar. Returns (url, label) or (None, None). Only an absolute
    http(s) URL with a host is accepted, so a configured value can never become a `javascript:` link; the label
    defaults to the URL's host and is cut to 60 characters."""
    url = str(setting("server", "home_url", "", env="KANBAN_HOME_URL", cast=str) or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, None
    label = str(setting("server", "home_label", "", env="KANBAN_HOME_LABEL", cast=str) or "")
    label = " ".join("".join(ch if ch.isprintable() else " " for ch in label).split())[:60] or parts.hostname
    return url, label


def load():
    """Parse <home>/config.toml, cached by (path, mtime_ns, size). Missing file -> {}."""
    path = os.path.join(home(), "config.toml")
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    cached = _LOAD_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"invalid config {path}: {e}")
    _LOAD_CACHE[path] = (key, data)
    return data


def _reset_cache():
    """Test hook: forget cached config.toml contents."""
    _LOAD_CACHE.clear()


def setting(section, key, default, env=None, cast=int):
    """env > config.toml > default. `cast` converts env/toml scalars; pass
    cast=None for values that are already the right type (e.g. TOML lists)."""
    if env:
        v = os.environ.get(env)
        if v:
            return cast(v) if cast else v
    v = load().get(section, {}).get(key)
    if v is not None:
        return cast(v) if cast else v
    return default


def flag(section, key, default, env=None):
    """Boolean setting: env > config.toml > default. Env strings '0', 'false',
    'off' and 'no' count as false; everything else non-empty as true."""
    if env:
        e = os.environ.get(env)
        if e is not None:
            return e.strip().lower() not in ("", "0", "false", "off", "no")
    v = load().get(section, {}).get(key)
    if v is not None:
        return bool(v)
    return default

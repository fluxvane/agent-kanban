"""Where a request comes from: the public URL, trusted proxies (X-Forwarded-For / -Proto), and the Host/Origin
allowlist that blocks DNS rebinding."""

import ipaddress
import os
from urllib.parse import urlsplit

from agent_kanban import config


def public_url():
    """`KANBAN_PUBLIC_URL` / `[server] public_url` (e.g. https://kanban.example.com): the
    trusted external address of the service, or None. Only scheme and host[:port] are used."""
    return config.setting("server", "public_url", None, env="KANBAN_PUBLIC_URL", cast=str) or None


def parse_trusted_proxies(value):
    """CIDR list (comma-separated string or TOML list) -> [ip_network]. Empty = trust nothing.
    A bad entry raises ValueError at startup rather than silently trusting nothing/everything."""
    if isinstance(value, str):
        value = value.split(",")
    nets = []
    for entry in value or ():
        entry = str(entry).strip()
        if entry:
            try:
                nets.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                raise ValueError(f"trusted_proxies: {entry!r} is not an IP address or CIDR") from None
    return nets


def _trusted_proxies():
    return parse_trusted_proxies(
        config.setting("server", "trusted_proxies", [], env="KANBAN_TRUSTED_PROXIES", cast=None)
    )


def _as_ip(text):
    try:
        ip = ipaddress.ip_address((text or "").strip())
    except ValueError:
        return None
    return ip.ipv4_mapped if getattr(ip, "ipv4_mapped", None) else ip


def _is_trusted(ip, nets):
    return ip is not None and any(ip in n for n in nets if n.version == ip.version)


def _trusted_peer(handler):
    """True iff the TCP peer of this request is one of the configured trusted proxies."""
    nets = getattr(handler.server, "trusted_proxies", ())
    return bool(nets) and _is_trusted(_as_ip(handler.client_address[0]), nets)


def client_ip(handler):
    """The client address: the TCP peer, unless the peer is a trusted proxy, in which case the
    right-most X-Forwarded-For entry that is not itself a trusted proxy."""
    peer = _as_ip(handler.client_address[0])
    if not _trusted_peer(handler):
        return str(peer) if peer else handler.client_address[0]
    nets = handler.server.trusted_proxies
    for part in reversed((handler.headers.get("X-Forwarded-For") or "").split(",")):
        ip = _as_ip(part)
        if ip is None:
            break  # garbage from a proxy we trust: do not guess
        if not _is_trusted(ip, nets):
            return str(ip)
    return str(peer)


def is_secure_request(handler):
    """True iff the browser reached us over TLS: a trusted proxy said `X-Forwarded-Proto: https`, or
    the request carries the public host of an https KANBAN_PUBLIC_URL. Cookies get `Secure` from this."""
    if _trusted_peer(handler):
        proto = (handler.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto:
            return proto == "https"
    pub = getattr(handler.server, "public_url", None)
    if pub is None:
        return False
    u = urlsplit(pub)
    return u.scheme == "https" and (handler.headers.get("Host") or "").lower() == u.netloc.lower()


def _normalize_host_entry(entry: str, port: int) -> str | None:
    """'host' or 'host:port' -> lowercased 'host:port' (Host headers are
    case-insensitive, matching the lowercasing _guard() does on the incoming
    header). Bracketed IPv6 ('[::1]' or '[::1]:port') gets the default port
    appended when missing, same as any other form."""
    entry = entry.strip()
    if not entry:
        return None
    entry = entry.lower()  # Host headers are case-insensitive; _guard() lowercases too
    if entry.startswith("["):
        return entry if "]:" in entry else f"{entry}:{port}"
    head, sep, tail = entry.rpartition(":")
    if sep and tail.isdigit():
        return entry
    return f"{entry}:{port}"


def _compute_allowed_hosts(bind_host: str, port: int, allow_hosts=None, public=None) -> set[str]:
    """Host/Origin allowlist. Always trusts loopback on the bound port — the
    MCP/CLI clients use it regardless of --host — plus:
      * the bind address itself, when it names a specific interface (not a
        wildcard like 0.0.0.0/::), since binding there is itself a deliberate
        choice to accept that address;
      * anything passed via `allow_hosts` (CLI --allow-host, repeatable, or
        KANBAN_ALLOW_HOSTS, comma-separated) — this is how a wildcard bind
        (0.0.0.0) opts a LAN address in;
      * the host of `public` (KANBAN_PUBLIC_URL), exactly as a browser sends it (no port
        appended: https://x.example -> `x.example`).
    Nothing outside this set is trusted, which is what stops DNS rebinding."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if (bind_host or "").lower() not in ("0.0.0.0", "::", "", "127.0.0.1", "localhost", "::1"):
        norm = _normalize_host_entry(bind_host, port)
        if norm:
            hosts.add(norm)
    for entry in allow_hosts or ():
        norm = _normalize_host_entry(entry, port)
        if norm:
            hosts.add(norm)
    if public:
        hosts.add(urlsplit(public).netloc.lower())
    return hosts


def _compute_allowed_origins(hosts: set[str], public=None) -> set[str]:
    """Origins a POST may carry. Every allowed host gets `http://` (today's behaviour: loopback,
    LAN). The public host gets `https://` always (TLS terminates in front of us, so browsers send
    https origins) and `http://` only when KANBAN_PUBLIC_URL itself is http or loopback."""
    origins = {f"http://{h}" for h in hosts}
    if public:
        u = urlsplit(public)
        netloc = u.netloc.lower()
        origins.add(f"https://{netloc}")
        if u.scheme == "https" and (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            origins.discard(f"http://{netloc}")
    return origins


def require_ipv4_host(host: str) -> None:
    """`ThreadingHTTPServer` binds AF_INET only; an IPv6 literal (any colon —
    '::1', '::', '[::1]', a full address) doesn't raise a clean error from the
    socket layer, it crashes with a raw traceback. Reject it up front with a
    message that says why, instead of implying IPv6 --host works because
    --allow-host (pure string matching) accepts IPv6 forms fine."""
    if host and ":" in host:
        raise ValueError(f"--host {host!r}: IPv6 bind addresses are not supported; use an IPv4 address or hostname")


def _env_allow_hosts():
    v = os.environ.get("KANBAN_ALLOW_HOSTS")
    return [h for h in v.split(",") if h.strip()] if v else None

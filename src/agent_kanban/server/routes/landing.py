"""The public home page of a hosted server and the files crawlers ask for, all off unless KANBAN_LANDING_PAGE is set.

GET /              static/home.html for a visitor without a session; the board for everybody else
GET /robots.txt    crawlers may read the public pages, not the API
GET /sitemap.xml   the public pages
GET /llms.txt      the product in plain Markdown, for AI assistants

Off by default because it presents the product: a company's own board should greet its people with the sign-in screen,
and copies of the page on other servers would compete with it in search results.

The screenshots are listed in static/home-shots.json. The page only names them (`{{SHOT board}}`), so a new capture is a
new file and a changed line there, never a change to the page or its animation: docs/HOME_PAGE.md.
"""

import html
import json
import os
import re
from urllib.parse import parse_qs

from agent_kanban import __version__, config
from agent_kanban.auth import authz, sessions

FILES = {"/robots.txt": "robots.txt", "/sitemap.xml": "sitemap.xml", "/llms.txt": "llms.txt"}
# Added to a shared link by newsletters, ads and social sites. Any other parameter belongs to the board
# (`/?board=...&task=7`, `/?signin=1`), so a new one never lands on the home page by mistake.
_CAMPAIGN = frozenset({"ref", "gclid", "fbclid", "msclkid"})
_SHOT = re.compile(r"\{\{SHOT ([a-z-]+)( eager)?\}\}")


def enabled():
    """Only a hosted server has visitors: without sign-in, or without a public address, whoever opens `/` is the
    board's owner and wants the board."""
    return (
        config.flag("server", "landing_page", False, env="KANBAN_LANDING_PAGE")
        and authz.mode() == "required"
        and config.public_url() is not None
    )


def _is_visitor(h, qs):
    """No session cookie, and an address that names nothing on the board. The cookie is not checked against the
    database: with an expired one the board shows its sign-in screen, which is what a returning user needs."""
    if any(not (key in _CAMPAIGN or key.startswith("utm_")) for key in parse_qs(qs, keep_blank_values=True)):
        return False
    return sessions.request_session(h.headers.get("Cookie")) is None


def shot_html(shot, eager=False):
    """The <figure> of one entry of home-shots.json. The real size is in the markup, so nothing moves when it loads."""
    load = 'fetchpriority="high"' if eager else 'loading="lazy"'
    focus = f' data-focus="{" ".join(str(float(v)) for v in shot["focus"])}"' if "focus" in shot else ""
    note = "<figcaption>Temporary screenshot, demo data</figcaption>" if shot.get("temporary") else ""
    return (
        f'<figure class="shot" data-moves><img src="/static/{html.escape(shot["file"])}" width="{int(shot["width"])}" '
        f'height="{int(shot["height"])}" {load} decoding="async"{focus} alt="{html.escape(shot["alt"])}">{note}</figure>'
    )


def _page(static_dir):
    with open(os.path.join(static_dir, "home.html"), encoding="utf-8") as f:
        page = f.read()
    with open(os.path.join(static_dir, "home-shots.json"), encoding="utf-8") as f:
        shots = json.load(f)
    return _SHOT.sub(lambda m: shot_html(shots[m[1]], eager=bool(m[2])), page).encode()


def handle_get(h, static_dir, path, qs):
    """True when the request was one of these (and has been answered)."""
    if path not in FILES and path != "/":
        return False
    if not enabled():
        return False
    fill = {"{{ORIGIN}}": config.public_url(), "{{VERSION}}": __version__}
    if path in FILES:
        h._send_file(os.path.join(static_dir, FILES[path]), fill=fill)
    elif _is_visitor(h, qs):
        h._send_asset(_page(static_dir), "text/html", csp=True, fill=fill, compress=True, vary="Cookie")
    else:
        h._send_file(os.path.join(static_dir, "index.html"), csp=True, vary="Cookie")
    return True

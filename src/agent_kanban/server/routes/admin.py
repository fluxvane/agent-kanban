"""The Admin page's API: GET /api/admin/usage (core/usage.py). Only a signed-in super admin gets an answer; for anybody
else, an API token included, the page does not exist (404)."""

from agent_kanban import core as k
from agent_kanban.core import usage

PATH = "/api/admin/usage"


def handle_get(h, path):
    """True when the request was this one (and has been answered)."""
    if path != PATH:
        return False
    h._send(200, k.dumps(usage.overview()))
    return True

"""`POST /mcp`: the MCP "Streamable HTTP" transport, JSON-response mode, no sessions.

Spec (2025-06-18) https://modelcontextprotocol.io/specification/2025-06-18/basic/transports :
- one endpoint, POST carries ONE JSON-RPC message; a request is answered with `Content-Type:
  application/json` (the server may choose a JSON body instead of an SSE stream), a notification with
  `202 Accepted` and no body (a message without a method is an Invalid Request, not a notification);
  `GET` answers 405 because we offer no SSE stream
  (a server MUST either stream or say 405); no `Mcp-Session-Id` is issued, which is allowed;
- `MCP-Protocol-Version` is sent by clients after initialize; a missing one means 2025-03-26. The spec
  says an unsupported value must be 400. We are tolerant on purpose: any well-formed date is accepted
  (the tool surface does not change between those revisions) and only garbage is a 400;
- Origin must be validated (DNS rebinding): the web server's write guard already does that for every POST;
- JSON-RPC batches were removed from the protocol in 2025-06-18: a batch is a 400.

Register it in Claude Code (https://code.claude.com/docs/en/mcp, "Add a remote HTTP server"):

    claude mcp add --transport http kanban https://kanban.example.com/mcp \\
        --header "Authorization: Bearer <token>" --header "X-Kanban-Board: <board>"

There is no local process to read a cwd, so the default board comes from the `X-Kanban-Board` header (a
`board` tool argument still wins), or from `?board=` in the URL for clients that cannot set headers;
without any of them the tools that need a board answer with an error that names the header.
"""

import json
import re
import urllib.parse

from agent_kanban.client import mcp_server
from agent_kanban.core import boards
from agent_kanban.server import rpc

_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MISSING_BOARD = "no board given: send the X-Kanban-Board header (or pass `board` in the tool arguments)"


def _rpc_error(h, status, code, message):
    h._send(status, mcp_server.dumps(mcp_server.message(None, error={"code": code, "message": message})))


def _accepted(h):
    """202 with no body (the spec: no content type either)."""
    h.send_response(202)
    h.send_header("Content-Length", "0")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Cache-Control", "no-store")
    h.end_headers()


def get(h):
    """GET /mcp: we do not open an SSE stream (the spec's "405 Method Not Allowed")."""
    body = b'{"error":"this MCP endpoint only accepts POST"}'
    h.send_response(405)
    h.send_header("Allow", "POST")
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(body)


def post(h, raw):
    from contextlib import nullcontext

    from agent_kanban.auth import authz

    version = h.headers.get("MCP-Protocol-Version")
    if version is not None and not _VERSION_RE.match(version.strip()):
        return _rpc_error(h, 400, -32600, "bad MCP-Protocol-Version header")
    ok, principal = rpc.authenticate_machine(h)
    if not ok:
        return
    try:
        req = json.loads(raw)
    except ValueError:
        return _rpc_error(h, 400, -32700, "parse error: the body is not JSON")
    if isinstance(req, list):
        return _rpc_error(h, 400, -32600, "JSON-RPC batches are not supported: send one message per POST")
    if not isinstance(req, dict):
        return _rpc_error(h, 400, -32600, "invalid request: expected a JSON-RPC object")
    if "method" not in req:
        # A JSON-RPC request carries a method; without one it is an Invalid Request, and a
        # client that waits for the reply it never gets would hang. Only a real notification
        # (a method, no id) is answered with 202.
        return _rpc_error(h, 400, -32600, "invalid request: missing method")
    if req.get("id") is None:
        return _accepted(h)  # a notification
    # Header first; some MCP clients cannot set custom headers and use ?board= in the URL instead.
    board = (
        (h.headers.get("X-Kanban-Board") or "").strip()
        or (urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query).get("board") or [""])[0].strip()
        or None
    )
    if board not in (None, "*") and not boards.BOARD_RE.match(board):
        return _rpc_error(h, 400, -32602, "bad X-Kanban-Board header: not a valid board name")
    out = []

    def collect(id_, result=None, error=None):
        out.append(mcp_server.message(id_, result, error))

    try:
        with boards.request_board(board, "header:X-Kanban-Board", MISSING_BOARD):
            with authz.use(principal) if principal is not None else nullcontext():
                mcp_server.dispatch(req, collect, local_fs=False)
    except Exception as e:
        rpc.log_internal("mcp", e)
        return _rpc_error(h, 500, -32603, "internal error")
    h._send(200, mcp_server.dumps(out[0]))

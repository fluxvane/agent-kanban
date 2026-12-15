"""Task attachments in the screenshot bucket: GET /api/s3/<key> (streamed through a fresh presign),
GET /api/s3-list?card=<id>, and POST /api/s3-upload?card=<id> (image paste)."""

import json
import shutil
from urllib.error import HTTPError
from urllib.parse import parse_qs

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import history
from agent_kanban.server import runtime
from agent_kanban.storage import s3

UPLOAD_PATH = "/api/s3-upload"
UPLOAD_TYPES = frozenset(s3.IMAGE_TYPES.values())


def _card_task(card):
    """The task behind an attachment folder, when the caller may see it; None otherwise.

    Attachments follow their task, so they carry its scope: a task another member created
    (or holds) stays invisible here, exactly as in the task routes."""
    if not (card.isascii() and card.isdigit()) or len(card) > 18:
        return None
    tid = int(card)
    task = k.get_task(tid, 1)
    return task if task is not None else history.get_closed_task(tid)


def _card_readable(card):
    """Whether the caller may read the attachments of `card`.

    Principals that read every board (owners, SYSTEM) may read any key; the others only
    the tasks they can see themselves."""
    if authz.visible_boards() is None:
        return True
    return _card_task(card) is not None


class UploadError(ValueError):
    """An image the server will not store. `status`/`message` are the HTTP answer the upload route
    sends, and the text a caller in-process (the kanban_attach MCP tool) is shown."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def authorize_upload(card):
    """The task behind an upload folder when the caller may write to it, else UploadError — a hidden
    task answers exactly like a missing one. Raises authz.PermissionDenied like the task routes."""
    card = str(card)
    if not (card.isascii() and card.isdigit()) or len(card) > 18:
        raise UploadError(400, "card must be a task id")
    task = _card_task(card)
    if task is None:
        raise UploadError(404, "not found")
    authz.check_task(task, "upload")
    authz.require(task["board"], "write")
    return task


def store_image(card, data):
    """Put one image (already authorized by authorize_upload) into the task's folder.
    -> {"key", "markdown"}; the markdown is what a description or note embeds."""
    if not s3.enabled():
        raise UploadError(503, "s3 not configured")
    ext = s3.sniff_image(data)
    if ext is None:
        raise UploadError(415, "not a png, jpeg, gif or webp image")
    key = s3.new_key(int(card), ext)
    try:
        s3.put_object(key, data, s3.IMAGE_TYPES[ext])
    except (HTTPError, OSError):
        runtime.log("upload failed", level="error", card=str(card))
        raise UploadError(502, "upload failed") from None
    return {"key": key, "markdown": f"![image]({key})"}


class AttachmentRoutes:
    def _s3_object(self, key):
        """Stream one bucket object through a fresh server-side presign, so old
        notes with expired links keep working and no credential reaches the page."""
        key = s3.valid_key(key)
        if key is None or not _card_readable(key.split("/", 1)[0]):
            return self._send(404, '{"error":"not found"}')
        if not s3.enabled():
            return self._send(503, '{"error":"s3 not configured"}')
        try:
            r = s3.open_object(key)
        except HTTPError as e:
            return self._send(404 if e.code in (403, 404) else 502, '{"error":"object unavailable"}')
        except OSError:
            return self._send(502, '{"error":"s3 unreachable"}')
        with r:
            ctype, inline = s3.content_type(key)
            if not r.headers.get("Content-Length"):
                self.close_connection = True  # no length to frame the body with: it ends with the connection
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if r.headers.get("Content-Length"):
                self.send_header("Content-Length", r.headers["Content-Length"])
            if not inline:
                self.send_header("Content-Disposition", "attachment")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            shutil.copyfileobj(r, self.wfile)

    def _s3_list(self, card):
        if not card.isdigit():
            return self._send(400, '{"error":"card must be a task id"}')
        if not _card_readable(card):
            return self._send(404, '{"error":"not found"}')
        if not s3.enabled():
            return self._send(200, k.dumps({"enabled": False, "items": []}))
        try:
            items = s3.list_card(int(card))
        except (OSError, ValueError, SyntaxError):
            return self._send(502, '{"error":"s3 unreachable"}')
        return self._send(200, k.dumps({"enabled": True, "items": items}))

    def _upload(self):
        """POST /api/s3-upload?card=<task id>, body = one image. Needs write access to the task
        itself and to its board; stored at "<card>/<time>-<random>.<ext>" with the type sniffed from
        the bytes. 201 {key, markdown}."""
        card = (parse_qs(self.path.partition("?")[2]).get("card") or [""])[0]
        try:
            authorize_upload(card)  # card format first, then the caller's access
        except UploadError as e:
            return self._send(e.status, json.dumps({"error": e.message}))
        except authz.PermissionDenied as e:
            return self._deny(e)
        except Exception as e:  # outside _write's handler: answer instead of dropping the connection
            runtime.log("request failed", level="error", method="POST", error=type(e).__name__)
            return self._send(500, '{"error":"internal"}')
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in UPLOAD_TYPES:
            return self._send(415, '{"error":"content-type must be a png, jpeg, gif or webp image"}')
        if not s3.enabled():
            return self._send(503, '{"error":"s3 not configured"}')
        self.connection.settimeout(30)
        data = self._read_body(int(self.headers.get("Content-Length", 0)))  # _admit() validated and capped it
        try:
            out = store_image(card, data)
        except UploadError as e:
            return self._send(e.status, json.dumps({"error": e.message}))
        self._send(201, json.dumps(out))

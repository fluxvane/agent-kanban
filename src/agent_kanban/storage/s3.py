"""Access to the screenshot bucket (MinIO/S3) for the web UI: read, list, and image uploads.

The server signs short-lived SigV4 URLs itself, so notes can keep plain object
keys (or long-expired presigned links) and the browser never sees a credential.
Credentials come from the environment only (KANBAN_S3_ACCESS_KEY /
KANBAN_S3_SECRET_KEY); endpoint, bucket and region may also be set in
config.toml [s3]. The endpoint has no default: without KANBAN_S3_ENDPOINT / [s3] endpoint the
feature is off. Stdlib only."""

import hashlib
import hmac
import os
import re
import secrets
import time
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlsplit

from agent_kanban import config

PRESIGN_SECS = 300
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def settings():
    return {
        "endpoint": config.setting("s3", "endpoint", "", env="KANBAN_S3_ENDPOINT", cast=str).rstrip("/"),
        "bucket": config.setting("s3", "bucket", "agent-kanban", env="KANBAN_S3_BUCKET", cast=str),
        "region": config.setting("s3", "region", "us-east-1", env="KANBAN_S3_REGION", cast=str),
        "access_key": os.environ.get("KANBAN_S3_ACCESS_KEY", ""),
        "secret_key": os.environ.get("KANBAN_S3_SECRET_KEY", ""),
    }


def enabled(cfg=None):
    cfg = cfg or settings()
    return bool(cfg["endpoint"] and cfg["access_key"] and cfg["secret_key"])


def valid_key(key):
    """An object key the proxy may fetch, or None."""
    if not key or len(key) > 1024 or key.startswith("/") or key.endswith("/") or _CTRL.search(key):
        return None
    if any(part in ("", ".", "..") for part in key.split("/")):
        return None
    return key


def parse_ref(ref, cfg=None):
    """Object key for any way a note points into the bucket, else None:
    https://<endpoint>/<bucket>/<key>[?expired-signature], s3://<bucket>/<key>,
    <bucket>/<key>, or a bare "<card-id>/<file>"."""
    cfg = cfg or settings()
    ref = (ref or "").strip()
    bucket = cfg["bucket"]
    if ref.lower().startswith(("http://", "https://")):
        u, e = urlsplit(ref), urlsplit(cfg["endpoint"])
        if (u.scheme, u.netloc.lower()) != (e.scheme, e.netloc.lower()):
            return None
        prefix = f"/{bucket}/"
        path = unquote(u.path)
        return valid_key(path[len(prefix) :]) if path.startswith(prefix) else None
    for prefix in (f"s3://{bucket}/", f"{bucket}/"):
        if ref.startswith(prefix):
            return valid_key(ref[len(prefix) :])
    if re.match(r"^\d+/[^\s]+$", ref):
        return valid_key(ref)
    return None


def content_type(key):
    """(content-type, inline?) — only raster images render inline; everything
    else is a download, so nothing in the bucket can run script on our origin."""
    ext = os.path.splitext(key.lower())[1]
    if ext in IMAGE_TYPES:
        return IMAGE_TYPES[ext], True
    return "application/octet-stream", False


def _enc(s, safe="-_.~"):
    return quote(s, safe=safe)


def sign_url(host, path, params, *, access_key, secret_key, region, expires, now, scheme="https", method="GET"):
    """SigV4 query-string presign of a request (GET by default) with only the host header signed."""
    t = time.gmtime(now)
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", t)
    day = amz_date[:8]
    scope = f"{day}/{region}/s3/aws4_request"
    q = dict(params or {})
    q.update(
        {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": "host",
        }
    )
    query = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(q.items()))
    creq = "\n".join([method, path, query, f"host:{host}", "", "host", "UNSIGNED-PAYLOAD"])
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(creq.encode()).hexdigest()])
    key = ("AWS4" + secret_key).encode()
    for part in (day, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, sts.encode(), hashlib.sha256).hexdigest()
    return f"{scheme}://{host}{path}?{query}&X-Amz-Signature={sig}"


def presign(key=None, params=None, expires=PRESIGN_SECS, now=None, cfg=None, method="GET"):
    """Short-lived path-style URL for an object (or the bucket itself when key is None)."""
    cfg = cfg or settings()
    e = urlsplit(cfg["endpoint"])
    path = "/" + _enc(cfg["bucket"]) + ("/" + _enc(key, safe="-_.~/") if key else "")
    return sign_url(
        e.netloc,
        path,
        params,
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        region=cfg["region"],
        expires=expires,
        now=time.time() if now is None else now,
        scheme=e.scheme,
        method=method,
    )


def _get(url, timeout):
    # Some CDNs in front of an endpoint reject the default Python-urllib agent.
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "agent-kanban"}), timeout=timeout)


def open_object(key, timeout=15):
    return _get(presign(key), timeout)


def list_card(card_id, limit=200, timeout=10):
    """[{key, size, modified}] under "<card_id>/", newest first."""
    url = presign(params={"list-type": "2", "prefix": f"{int(card_id)}/", "max-keys": str(limit)})
    with _get(url, timeout) as r:
        root = ET.fromstring(r.read())
    ns = {"s3": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    p = "s3:" if ns else ""
    items = [
        {
            "key": c.findtext(f"{p}Key", "", ns),
            "size": int(c.findtext(f"{p}Size", "0", ns) or 0),
            "modified": c.findtext(f"{p}LastModified", "", ns),
        }
        for c in root.findall(f"{p}Contents", ns)
    ]
    return sorted((i for i in items if valid_key(i["key"])), key=lambda i: i["modified"], reverse=True)


def sniff_image(data):
    """The extension of a raster image recognised by its first bytes (png, jpg, gif, webp), else None. The type
    of an upload comes from here, never from the client's Content-Type, so nothing but an image is stored."""
    head = bytes(data[:12])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def new_key(card_id, ext):
    """A fresh object key under the card's folder: "<card>/<UTC time>-<random>.<ext>"."""
    return f"{int(card_id)}/{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(4)}{ext}"


def put_object(key, data, ctype, timeout=30):
    """Store `data` at `key` through a short-lived presigned PUT. Raises urllib's HTTPError / OSError on failure."""
    req = urllib.request.Request(
        presign(key, method="PUT"),
        data=bytes(data),
        method="PUT",
        headers={"Content-Type": ctype, "User-Agent": "agent-kanban"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        r.read()

"""Response caching helpers: gzip negotiation, and the strong ETag built from one cheap whole-database change token."""

import hashlib
import os
import re
import time

from agent_kanban.storage import db as _db

GZIP_MIN_BYTES = 1024  # smaller JSON bodies aren't worth the CPU or the header


def _accepts_gzip(handler):
    """True when the request's Accept-Encoding allows gzip (q=0 means refused)."""
    header = getattr(handler, "headers", None) and handler.headers.get("Accept-Encoding")
    for part in (header or "").split(","):
        coding, _, params = part.partition(";")
        if coding.strip().lower() in ("gzip", "x-gzip", "*"):
            q = re.search(r"q\s*=\s*([0-9.]+)", params)
            try:
                return q is None or float(q.group(1)) > 0
            except ValueError:
                return False
    return False


# One statement that moves on *any* committed write that changes what the board shows:
# new events, task UPDATEs that log nothing (lease renewals, board renames, gc deletes),
# presence writes, MR-state syncs. Counts catch inserts/deletes; sums catch in-place edits.
_TAG_SQL = """SELECT
  (SELECT COALESCE(MAX(id), 0) FROM events) AS ev,
  (SELECT COUNT(*) FROM tasks) AS tc,
  (SELECT COALESCE(SUM(updated_at), 0) FROM tasks) AS tu,
  (SELECT COALESCE(SUM(lease_expires_at), 0) FROM tasks) AS tl,
  (SELECT COALESCE(SUM(reaped_at), 0) FROM tasks) AS tr,
  (SELECT COUNT(*) FROM presence) AS pc,
  (SELECT COALESCE(SUM(last_seen), 0) FROM presence) AS pl,
  (SELECT COUNT(*) FROM mr_state) AS mc,
  (SELECT COALESCE(SUM(checked_at), 0) FROM mr_state) AS ms,
  (SELECT COALESCE(SUM(updated_at), 0) FROM releases) AS ru,
  (SELECT COALESCE(SUM(hashtext(task_id || ':' || release_id)::bigint), 0) FROM release_tasks) AS rt,
  (SELECT md5(COALESCE(string_agg(name || lanes || wip_limits || description || COALESCE(archived_at::text, ''), ',' ORDER BY name), '')) FROM boards) AS bh"""


class _DataTag:
    """Change token for the whole database (see _TAG_SQL): a single cheap query, so an ETag
    built from it cannot miss a change that MAX(events.id) alone would. `nonce` is per
    process and database, so tags differ across server restarts and databases."""

    def __init__(self):
        self._nonces = {}

    def value(self):
        try:
            url = _db.url()
            c = _db.open_session("auto")
            try:
                row = c.execute(_TAG_SQL).fetchone()
            finally:
                c.close()
        except Exception:
            return None
        nonce = self._nonces.setdefault(url, os.urandom(6).hex())
        return nonce + "." + ".".join(str(v) for v in row.values())


_data_tag = _DataTag()


TAG_BUCKET_SECS = 30  # server-derived `stale` flags flip with the clock, not with a write


def _etag(request_path):
    """Strong ETag for a time-dependent read of the DB at `request_path`
    (path + query), or None when the database can't be read."""
    v = _data_tag.value()
    if v is None:
        return None
    raw = f"{v}|{int(time.time() // TAG_BUCKET_SECS)}|{request_path}"
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:20] + '"'


def _if_none_match(header, etag):
    if not header:
        return False
    return any(t.strip() == "*" or t.strip().removeprefix("W/") == etag for t in header.split(","))

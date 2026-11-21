"""Heuristic glob-vs-glob overlap check for the repo/path claim warning.

Two *patterns* (not concrete files) "overlap" if there's a plausible file
that both could match. This is deliberately a heuristic, not an exact
solver — it only ever feeds a non-blocking warning, so a false positive
(warns when work wouldn't really collide) is far cheaper than a false
negative (misses a real collision), and it stays cheap enough to run on
every claim.
"""

import fnmatch
import os
import re
from functools import lru_cache

_WILDCARD_RE = re.compile(r"[*?\[]")


def _norm(pattern):
    """Coerce to a stripped str — callers come from MCP/CLI input that isn't
    schema-validated at runtime, so a stray int/None here must not crash a
    claim; it just won't overlap anything meaningful."""
    return str(pattern or "").strip()


def _normalise(pattern):
    """Drop the '.' path components so './src/**' and 'src/**' name the same
    tree. '**' is a segment of its own and is left alone; a pattern made of
    dots only keeps its text."""
    segs = [seg for seg in pattern.split("/") if seg != "."]
    return "/".join(segs) if segs else pattern


def _literal_segments(pattern):
    """Leading '/'-separated segments of `pattern` that contain no wildcard
    character, as a list — e.g. "src/services/album/**" -> ["src","services",
    "album"]. Comparing whole segments (not raw string prefixes) avoids
    "src/services/album" wrongly appearing to contain "src/services/album2"."""
    out = []
    for seg in pattern.split("/"):
        if _WILDCARD_RE.search(seg):
            break
        out.append(seg)
    return out


@lru_cache(maxsize=8192)
def _info(pattern):
    """Per-pattern facts glob_overlap needs, computed once per distinct
    pattern: (normalised text, case-normalised text, compiled matcher for the
    pattern, leading literal segments). None for an empty pattern."""
    p = _normalise(_norm(pattern))
    if not p:
        return None
    nc = os.path.normcase(p)
    return p, nc, re.compile(fnmatch.translate(nc)).match, tuple(_literal_segments(p))


def _info_overlap(ia, ib):
    if ia is None or ib is None:
        return False
    if ia[0] == ib[0]:
        return True
    # Compare the leading run of non-wildcard path *segments*, so
    # "src/services/album/**" overlaps "src/services/album/state.py" and
    # "src/**" overlaps "src/x/y/z.py", but "src/album" does not overlap the
    # unrelated sibling "src/album2/...".
    sa, sb = ia[3], ib[3]
    n = min(len(sa), len(sb))
    if sa[:n] == sb[:n]:
        return True
    # Either pattern matching the other's literal text as a path is a strong signal
    # ("src/*.py" vs "src/main.py", or the reverse).
    return ib[2](ia[1]) is not None or ia[2](ib[1]) is not None


def glob_overlap(a, b):
    """True if glob patterns `a` and `b` could plausibly match a common path."""
    return _info_overlap(_info(_norm(a)), _info(_norm(b)))


def overlap_checker(paths_a):
    """paths_overlap(paths_a, ·) with `paths_a` prepared once — for testing one
    task's paths against many others."""
    a = [_info(_norm(x)) for x in paths_a] if paths_a else [_info("**")]

    def check(paths_b):
        b = [_info(_norm(y)) for y in paths_b] if paths_b else [_info("**")]
        return any(_info_overlap(x, y) for x in a for y in b)

    return check


def paths_overlap(paths_a, paths_b):
    """True if any pattern in `paths_a` overlaps any pattern in `paths_b`.
    An empty/missing list is treated as "everything" (['**']) — a task with
    no declared paths is assumed to potentially touch anything in its repo,
    which is the conservative (warn-more, not less) choice for a warning."""
    return overlap_checker(paths_a)(paths_b)

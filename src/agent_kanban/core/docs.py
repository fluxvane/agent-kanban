"""Docs: the plans, decisions and notes of a board, as flat Markdown pages with a history.

Unlike tasks, a doc is shared: every member of the board reads and edits all of them. Only its links follow the
per-user task scope: a linked task the caller may not see is left out.

Concurrent writers never lose text. Replacing a whole body needs the revision it was based on (`base_rev`); `edits`
(find/replace) and `append` apply to the latest text under a row lock, so they need none. Each change of title or
body is a revision; gc keeps the newest KEEP_REVISIONS.
"""

import re

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core._base import _like_esc, _norm_task_ids
from agent_kanban.core.ops import _op_replay, _op_stmts, _scope_op, _store_op_stmts
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact
from agent_kanban.core.tasks import _progress

DOC_KINDS = ("plan", "decision", "note")
DOC_STATUSES = ("active", "superseded", "archived")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
BODY_MAX_BYTES = 256 * 1024
TITLE_MAX = 200
SUMMARY_MAX = 200
OUTLINE_OVER_CHARS = 20_000  # a longer body is answered with its outline unless a section or `full` is asked for
KEEP_REVISIONS = 50
_MATCHES_MAX = 3
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_HEADING = re.compile(r"(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
_META = (
    "d.id, d.board, d.slug, d.kind, d.title, d.status, s.slug AS superseded_by, d.rev, d.created_at, d.updated_at, "
    "d.updated_by, octet_length(d.body) AS size"
)
_FROM = "FROM docs d LEFT JOIN docs s ON s.id = d.superseded_by"


# ---- validation --------------------------------------------------------------------------------


def _text(value, name, limit=None):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if limit and len(value) > limit:
        raise ValueError(f"{name} is too long ({len(value)} > {limit} characters)")
    return value


def _one_of(value, name, allowed):
    if value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}")
    return value


def _slug(value, name="slug"):
    if not isinstance(value, str) or not SLUG_RE.fullmatch(value) or redact(value)[1]:
        raise ValueError(f"{name} must be 1-80 characters of a-z, 0-9 and dash, starting with a letter or digit")
    return value


def _board(board):
    name = boards.resolve(board)[0]
    if name == "*":
        raise ValueError("docs belong to one board: name it instead of '*'")
    return name


def _lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize(text):
    """One trailing newline and no blank lines around, so an editor's habits do not make revisions."""
    text = _lf(text).strip("\n").rstrip()
    return text + "\n" if text else ""


def _missing(slug, board):
    return ValueError(f"doc {slug!r} not found on board {board!r}")


# ---- sections ----------------------------------------------------------------------------------


def _headings(body):
    """[(offset, level, title)] of the ATX headings outside code fences."""
    out, fence, pos = [], None, 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\n")
        m = _FENCE.fullmatch(text)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                fence = None
        elif m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
        elif h := _HEADING.fullmatch(text):
            out.append((pos, len(h.group(1)), h.group(2)))
        pos += len(line)
    return out


def _sections(body):
    """[{n, level, title, start, end}]; a section runs to the next heading of its level or higher. 0 is the text
    before the first heading."""
    heads = _headings(body)
    first = heads[0][0] if heads else len(body)
    out = [{"n": 0, "level": 0, "title": "", "start": 0, "end": first}] if body[:first].strip() else []
    for i, (start, level, title) in enumerate(heads):
        end = next((s for s, lv, _ in heads[i + 1 :] if lv <= level), len(body))
        out.append({"n": i + 1, "level": level, "title": title, "start": start, "end": end})
    return out


def _outline(sections):
    return [{"n": s["n"], "level": s["level"], "title": s["title"], "chars": s["end"] - s["start"]} for s in sections]


def _section(body, wanted, full):
    """{body} of one section, named by its number in the outline or its title. Over OUTLINE_OVER_CHARS, unless `full`,
    only its start (its own text, up to its first subsection), plus the `outline` of its subsections and a `hint`."""
    wanted = str(wanted).strip()
    sections = _sections(body)
    hits = [s for s in sections if str(s["n"]) == wanted]
    if not hits:
        name = wanted.lstrip("#").strip().lower()
        hits = [s for s in sections if s["n"] and s["title"].lower() == name]
    if not hits:
        raise ValueError(f"no section {wanted!r}; read the doc without `section` to see its outline")
    if len(hits) > 1:
        raise ValueError(f"section {wanted!r} is ambiguous: use its number ({', '.join(str(s['n']) for s in hits)})")
    start, end = hits[0]["start"], hits[0]["end"]
    if full or end - start <= OUTLINE_OVER_CHARS:
        return {"body": body[start:end]}
    inner = [s for s in sections if start < s["start"] < end]
    own = min(inner[0]["start"] if inner else end, start + OUTLINE_OVER_CHARS)
    return {
        "body": body[start:own],
        "outline": _outline(inner),
        "hint": f"the section has {end - start} characters, this is its start ({own - start}): "
        + ("read its subsections, " if inner else "")
        + "or pass full=true",
    }


# ---- reads -------------------------------------------------------------------------------------


def _linked(where, args):
    """(sql, params) of the (doc_id, task_id) links the caller may see; archived tasks count. `where` is on `dt`."""
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    return (
        f"SELECT dt.doc_id, dt.task_id FROM doc_tasks dt JOIN tasks ON tasks.id = dt.task_id WHERE {where}{scope} "
        "UNION SELECT dt.doc_id, dt.task_id FROM doc_tasks dt JOIN task_archive a ON a.task_id = dt.task_id "
        f"WHERE {where}{old_scope}",
        [*args, *scope_args, *args, *old_args],
    )


def _work_stmt(board, slug):
    """The doc's linked tasks and their children the caller may see, live and archived."""
    ids = "ARRAY(SELECT dt.task_id{} FROM doc_tasks dt JOIN docs d ON d.id = dt.doc_id WHERE d.board=%s AND d.slug=%s)"
    readable, readable_args = authz.read_filter("board")
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    old_parent = "(payload::jsonb #>> '{task,parent_id}')"  # as in idx_task_archive_parent
    return (
        f"SELECT id, title, status, type, parent_id FROM tasks WHERE (id = ANY({ids.format('')}) "
        f"OR parent_id = ANY({ids.format('')})){readable}{scope} "
        "UNION ALL SELECT task_id, payload::jsonb #>> '{task,title}', payload::jsonb #>> '{task,status}', "
        f"COALESCE(payload::jsonb #>> '{{task,type}}', 'task'), {old_parent}::bigint FROM task_archive "
        f"WHERE (task_id = ANY({ids.format('')}) OR {old_parent} = ANY({ids.format('::text')})){readable}{old_scope} "
        "ORDER BY id",
        [*(board, slug) * 2, *readable_args, *scope_args, *(board, slug) * 2, *readable_args, *old_args],
    )


def _work(rows, linked):
    """What the doc is about, as [{id, title, status, type}]: the children of each linked task, or the task itself
    when it has none. So a plan linked to an epic counts what the epic counts."""
    rows = list(rows)
    parents = {r["parent_id"] for r in rows} & set(linked)
    return [
        {key: r[key] for key in ("id", "title", "status", "type")}
        for r in rows
        if r["parent_id"] in parents or (r["id"] in linked and r["id"] not in parents)
    ]


def _shape(row, tasks):
    out = {key: row[key] for key in row if key not in ("id", "body", "total")}
    out["age_days"] = max(0, int((_k._now() - row["updated_at"]) // 86400))
    out["tasks"] = sorted(tasks)
    return out


def _matching_lines(q):
    """(sql, params) of the JSON list of the first [line number, line] of d.body that contain `q`. It cuts lines like
    str.splitlines() and folds case like str.lower(), whatever the locale of the database, so that bodies stay there."""
    body, needle = "d.body", q.lower()
    args = []
    for sep in "\v\f\x1c\x1d\x1e\x85\u2028\u2029":  # the line ends besides \n (a stored body has no \r)
        body, args = f"replace({body}, %s, %s)", [*args, sep, "\n"]
    # lower() of the C locale folds A-Z; the other capitals of the letters in `q` are replaced one by one
    folded, fold_args = f'lower(replace({body}, %s, %s) COLLATE "C")', [*args, "\u0130", "i\u0307"]
    sigma = "\u03c3" in needle or "\u03c2" in needle  # lower() picks one of the two by its place in the word:
    if sigma:  # take them as equal here, and leave the choice to _matches()
        needle = needle.replace("\u03c2", "\u03c3")
        folded, fold_args = f"replace({folded}, %s, %s)", [*fold_args, "\u03c2", "\u03c3"]
    for low in sorted(set(needle)):
        for cap in sorted({low.upper(), low.title(), *"\u03f4\u1e9e\u2126\u212a\u212b"}):
            if cap.lower() == low and cap != low and not cap.isascii():
                folded, fold_args = f"replace({folded}, %s, %s)", [*fold_args, cap, low]
    return (
        "(SELECT json_agg(json_build_array(n, line) ORDER BY n) FROM (SELECT n, line FROM "
        f"unnest(string_to_array({body}, chr(10)), string_to_array({folded}, chr(10))) WITH ORDINALITY "
        "AS l(line, folded, n) WHERE strpos(folded, %s) > 0 ORDER BY n LIMIT %s) m)",
        [*args, *fold_args, needle, None if sigma else _MATCHES_MAX],
    )


def _matches(lines, q):
    """[{line, text}]: the first of the [number, line] pairs that contain `q`, each cut around the match."""
    q, out = q.lower(), []
    for n, line in lines:
        at = line.lower().find(q)
        if at >= 0:
            start = max(0, at - 60)
            out.append({"line": n, "text": line[start : start + 200].strip()})
            if len(out) == _MATCHES_MAX:
                break
    return out


def list_docs(board=None, kind=None, status=None, task_id=None, q=None, limit=None, offset=0):
    """{docs, total}: the board's docs without their text, newest change first. Only active ones unless `status` says
    otherwise ('all' for every status). `q` searches slug, title and text and adds the matching lines."""
    board = _board(board)
    authz.require(board, "read")
    where, args = "d.board=%s", [board]
    if kind is not None:
        where, args = where + " AND d.kind=%s", [*args, _one_of(kind, "kind", DOC_KINDS)]
    status = _one_of(status or "active", "status", (*DOC_STATUSES, "all"))
    if status != "all":
        where, args = where + " AND d.status=%s", [*args, status]
    if task_id is not None:
        sql, link_args = _linked("dt.task_id=%s", _norm_task_ids([task_id]))
        where, args = where + f" AND d.id IN (SELECT doc_id FROM ({sql}) v)", [*args, *link_args]
    if q:
        like = f"%{_like_esc(_text(q, 'q'))}%"
        where, args = where + " AND (d.slug ILIKE %s OR d.title ILIKE %s OR d.body ILIKE %s)", [*args, like, like, like]
    for name, value in (("limit", limit), ("offset", offset)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer")
    links_sql, links_args = _linked("dt.doc_id IN (SELECT id FROM docs WHERE board=%s)", [board])
    lines_sql, lines_args = _matching_lines(q) if q else ("NULL", [])  # run after the LIMIT, so only for this page
    with _session(write=False) as c:
        total, rows, links = c.batch(
            (f"SELECT COUNT(*) AS n {_FROM} WHERE {where}", args),
            (
                f"SELECT {_META}, {lines_sql} AS lines {_FROM} WHERE {where} "
                "ORDER BY d.updated_at DESC, d.id DESC LIMIT %s OFFSET %s",
                [*lines_args, *args, limit, offset or 0],
            ),
            (links_sql, links_args),
            last=True,
        )
        tasks = {}
        for r in links:
            tasks.setdefault(r["doc_id"], []).append(r["task_id"])
        out = []
        for r in rows:
            doc = _shape(r, tasks.get(r["id"], []))
            lines = doc.pop("lines")
            if q:
                doc["matches"] = _matches(lines or [], q)
            out.append(doc)
        return {"docs": out, "total": total.fetchone()["n"]}


def get_doc(slug, board=None, section=None, full=False, rev=None):
    """One doc with its text. Over OUTLINE_OVER_CHARS the text is replaced by an `outline`, unless `section` (number
    or title) or `full` is given; a long section is cut the same way, see _section. `rev` reads an older revision. Without `section` and `rev` a doc with linked tasks also
    has `work` (see _work) and its `progress` {done, total}."""
    board, slug = _board(board), _slug(slug)
    authz.require(board, "read")
    if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 1):
        raise ValueError("rev must be a positive integer")
    with _session(write=False) as c:
        doc_cur, link_cur, old_cur, *work_cur = c.batch(
            (f"SELECT {_META}, d.body {_FROM} WHERE d.board=%s AND d.slug=%s", (board, slug)),
            _linked("dt.doc_id = (SELECT id FROM docs WHERE board=%s AND slug=%s)", [board, slug]),
            (
                "SELECT r.title, r.body, r.summary, r.agent, r.created_at FROM doc_revisions r "
                "JOIN docs d ON d.id = r.doc_id WHERE d.board=%s AND d.slug=%s AND r.rev=%s",
                (board, slug, rev),
            ),
            *([_work_stmt(board, slug)] if section is None and rev is None else []),
            last=True,
        )
        row, old = doc_cur.fetchone(), old_cur.fetchone()
        tasks = [r["task_id"] for r in link_cur]
        work = _work(work_cur[0], tasks) if work_cur else []
    if row is None:
        raise _missing(slug, board)
    body, out = row["body"], {}
    if row["status"] == "superseded":
        out["notice"] = f"This doc is superseded: read {row['superseded_by']!r} instead."
    elif row["status"] == "archived":
        out["notice"] = "This doc is archived: it may no longer be true."
    out.update(_shape(row, tasks))
    if rev is not None and rev != row["rev"]:
        if old is None:
            raise ValueError(f"doc {slug!r} has no revision {rev} (now at {row['rev']}; old ones are removed)")
        body = old["body"]
        out.update(
            title=old["title"],
            rev=rev,
            latest_rev=row["rev"],
            size=len(body.encode()),
            summary=old["summary"],
            updated_by=old["agent"],
            updated_at=old["created_at"],
        )
    if work:
        out["progress"], out["work"] = _progress(work), work
    if section is not None:
        out.update(_section(body, section, full))
    elif len(body) > OUTLINE_OVER_CHARS and not full:
        out["outline"] = _outline(_sections(body))
        out["hint"] = f"{len(body)} characters: read one `section` (number or title), or pass full=true"
    else:
        out["body"] = body
    return out


def list_revisions(slug, board=None):
    """{revisions: [{rev, title, summary, agent, user, created_at, size}]}, newest first; `user` is the person behind
    the agent."""
    board, slug = _board(board), _slug(slug)
    authz.require(board, "read")
    with _session(write=False) as c:
        rows = c.execute(
            "SELECT r.rev, r.title, r.summary, r.agent, COALESCE(NULLIF(u.name, ''), u.email, '') AS user, "
            "r.created_at, octet_length(r.body) AS size FROM doc_revisions r JOIN docs d ON d.id = r.doc_id "
            "LEFT JOIN users u ON u.id = r.user_id WHERE d.board=%s AND d.slug=%s ORDER BY r.rev DESC",
            (board, slug),
            last=True,
        ).fetchall()
    if not rows:
        raise _missing(slug, board)
    return {"revisions": [dict(r) for r in rows]}


# ---- writes ------------------------------------------------------------------------------------


def _apply_edits(body, edits):
    for i, e in enumerate(edits):
        old, new = _lf(e["old"]), _lf(e["new"])
        n = body.count(old)
        if n != 1:
            raise ValueError(
                f"edits[{i}]: `old` "
                + ("is not in the latest text" if n == 0 else f"occurs {n} times, make it longer so it is unique")
                + "; nothing was changed"
            )
        body = body.replace(old, new)
    return body


def _check_edits(edits):
    ok = isinstance(edits, list) and edits
    if not ok or not all(
        isinstance(e, dict) and set(e) == {"old", "new"} and all(isinstance(v, str) for v in e.values()) and e["old"]
        for e in edits
    ):
        raise ValueError("edits must be a non-empty list of {old, new} strings (old not empty)")


def _clean_body(text):
    """(text to store, the line numbers where a secret was removed)."""
    clean, found = redact(text)
    if len(clean.encode()) > BODY_MAX_BYTES:
        raise ValueError(f"doc is too long ({len(clean.encode())} > {BODY_MAX_BYTES} bytes): split it")
    if not found:
        return clean, []
    had = set(text.splitlines())
    return clean, [n for n, ln in enumerate(clean.splitlines(), 1) if "[REDACTED:" in ln and ln not in had]


def _check_base(row, slug, base_rev, replaces):
    if base_rev is not None and base_rev != row["rev"]:
        raise ValueError(
            f"doc {slug!r} changed: it is at rev {row['rev']}, not {base_rev}. Read it again and merge your change"
        )
    if base_rev is None and replaces:
        raise ValueError(
            f"doc {slug!r} already exists at rev {row['rev']}: pass base_rev={row['rev']} (--base-rev) after reading "
            "it, or use edits/append"
        )


def write_doc(
    slug,
    agent,
    board=None,
    op_id=None,
    *,
    title=None,
    kind=None,
    body=None,
    edits=None,
    append=None,
    base_rev=None,
    summary="",
    status=None,
    superseded_by=None,
    tasks=None,
    remove_tasks=None,
):
    """Create or change a doc. The text comes from one of `body` (new doc, or a full replacement: needs `base_rev`),
    `edits` ([{old, new}], each `old` exactly once in the latest text) or `append`. `superseded_by` (a slug) also sets
    the status. `tasks`/`remove_tasks` link and unlink tasks of the board. Returns the doc's state without its text;
    `redacted_lines` names the lines where a secret was removed, `linked`/`unlinked` the task links that changed."""
    slug, board = _slug(slug), _board(board)
    if not _text(agent, "agent", 100).strip():
        raise ValueError("agent is required")
    if sum(x is not None for x in (body, edits, append)) > 1:
        raise ValueError("give one of body, edits or append")
    if edits is not None:
        _check_edits(edits)
    for name, value in (("body", body), ("append", append)):
        if value is not None:
            _text(value, name)
    if base_rev is not None and (isinstance(base_rev, bool) or not isinstance(base_rev, int)):
        raise ValueError("base_rev must be an integer")
    if title is not None:
        title = redact(" ".join(_text(title, "title", TITLE_MAX).split()))[0]
        if not title:
            raise ValueError("title must not be empty")
    summary = redact(_text(summary or "", "summary", SUMMARY_MAX))[0]
    if kind is not None:
        _one_of(kind, "kind", DOC_KINDS)
    if superseded_by is not None:
        if _slug(superseded_by, "superseded_by") == slug:
            raise ValueError("a doc cannot supersede itself")
        if status not in (None, "superseded"):
            raise ValueError("superseded_by goes with status superseded")
        status = "superseded"
    if status is not None:
        _one_of(status, "status", DOC_STATUSES)
    link, unlink = _norm_task_ids(tasks), _norm_task_ids(remove_tasks)
    if not (link or unlink) and all(x is None for x in (body, edits, append, title, kind, status)):
        raise ValueError("nothing to change")

    op_id = _scope_op(op_id)
    new_board = authz.ensure_board_access(board, "write")
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    now, user = _k._now(), authz.stamp()
    with _session(write=True) as c:
        prefix = _op_stmts(op_id)
        curs = c.batch(
            *prefix,
            boards.ensure_stmt(board),
            boards.lanes_stmt(board),
            ("SELECT * FROM docs WHERE board=%s AND slug=%s FOR UPDATE", (board, slug)),
            ("SELECT id, status FROM docs WHERE board=%s AND slug=%s", (board, superseded_by)),
            (
                f"SELECT id FROM tasks WHERE id = ANY(%s::bigint[]) AND board=%s{scope} "
                f"UNION SELECT task_id FROM task_archive WHERE task_id = ANY(%s::bigint[]) AND board=%s{old_scope}",
                (link, board, *scope_args, link, board, *old_args),
            ),
            (
                "SELECT task_id FROM doc_tasks WHERE doc_id = (SELECT id FROM docs WHERE board=%s AND slug=%s) "
                "AND task_id = ANY(%s::bigint[])",
                (board, slug, link + unlink),
            ),
        )
        hit, result = _op_replay(curs, op_id, "write_doc")
        if hit:
            return result
        _, lanes_cur, doc_cur, by_cur, task_cur, had_cur = curs[len(prefix) :]
        row, by = doc_cur.fetchone(), by_cur.fetchone()
        lost = set(link) - {r["id"] for r in task_cur}
        if lost:
            raise ValueError(f"task {min(lost)} not found on board {board!r}")
        if superseded_by is not None:
            if by is None:
                raise _missing(superseded_by, board)
            if by["status"] == "superseded" and not (row and row["superseded_by"] == by["id"]):
                raise ValueError(f"doc {superseded_by!r} is superseded itself: name the doc that replaced it")
        redacted = []
        if row is None:
            if body is None or base_rev:
                raise _missing(slug, board)  # edits/append/metadata of a doc that is not there: a mistyped slug
            if boards.parse_lanes_state(lanes_cur)[1]:
                raise ValueError(f"board {board!r} is archived: unarchive it to add docs")
            text, redacted = _clean_body(_normalize(body))
            if title is None:
                title = next((t for _, level, t in _headings(text) if level == 1 and t), slug)[:TITLE_MAX]
            old = {"title": None, "body": None, "kind": "note", "status": "active", "superseded_by": None, "rev": 0}
        else:
            old, text = row, row["body"]
            if edits is not None:
                text = _apply_edits(text, edits)
            elif append is not None:
                text = text + ("\n" if text else "") + _lf(append).strip("\n")
            elif body is not None:
                text = body
            if text != row["body"]:
                text, redacted = _clean_body(_normalize(text))
            title = title or row["title"]
            if (title, text) != (row["title"], row["body"]) or base_rev is not None and body is None:
                _check_base(row, slug, base_rev, body is not None and text != row["body"])
        kind, status = kind or old["kind"], status or old["status"]
        replaced_by = by["id"] if by else old["superseded_by"] if status == "superseded" else None
        if status == "superseded" and replaced_by is None:
            raise ValueError("status superseded needs superseded_by: the slug of the doc that replaces this one")
        new_text = (title, text) != (old["title"], old["body"])
        rev = old["rev"] + new_text
        changed = new_text or (kind, status, replaced_by) != (old["kind"], old["status"], old["superseded_by"])
        had = {r["task_id"] for r in had_cur}
        linked = sorted(set(link) - had - set(unlink))
        unlinked = sorted(set(unlink) & had)
        doc_id = row["id"] if row else None
        if row is None:
            made = c.execute(
                "INSERT INTO docs(board, slug, kind, title, body, status, superseded_by, rev, created_at, updated_at, "
                "updated_by, user_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (board, slug) DO NOTHING RETURNING id",
                (board, slug, kind, title, text, status, replaced_by, rev, now, now, agent, user),
            ).fetchone()
            if made is None:  # somebody created it between the read and the insert
                raise ValueError(f"doc {slug!r} was just created by somebody else: read it first")
            doc_id = made["id"]
        writes = []
        if row is not None and changed:
            writes.append(
                (
                    "UPDATE docs SET kind=%s, title=%s, body=%s, status=%s, superseded_by=%s, rev=%s, updated_at=%s, "
                    "updated_by=%s, user_id=%s WHERE id=%s",
                    (kind, title, text, status, replaced_by, rev, now, agent, user, doc_id),
                )
            )
        if new_text:
            writes.append(
                (
                    "INSERT INTO doc_revisions(doc_id, rev, title, body, summary, agent, user_id, created_at) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                    (doc_id, rev, title, text, summary, agent, user, now),
                )
            )
        if link:
            writes.append(
                (
                    "INSERT INTO doc_tasks(doc_id, task_id) SELECT %s, unnest(%s::bigint[]) ON CONFLICT DO NOTHING",
                    (doc_id, link),
                )
            )
        if unlink:
            writes.append(("DELETE FROM doc_tasks WHERE doc_id=%s AND task_id = ANY(%s::bigint[])", (doc_id, unlink)))
        out = {
            "board": board,
            "slug": slug,
            "kind": kind,
            "title": title,
            "status": status,
            "rev": rev,
            "created": row is None,
            "changed": bool(changed or linked or unlinked),
        }
        if linked:
            out["linked"] = linked
        if unlinked:
            out["unlinked"] = unlinked
        if redacted:
            out["redacted_lines"] = redacted
        writes += _store_op_stmts(op_id, out, "write_doc")
        if writes:
            c.batch(*writes, last=True)
    if new_board:
        authz.invalidate()
    return out


def delete_doc(slug, board=None):
    """Remove a doc for good: its text, its whole history and its task links. Needs the admin role, which every member of a board has. A doc that replaces
    another one stays, or that one would lead nowhere."""
    slug, board = _slug(slug), _board(board)
    authz.require(board, "admin")
    with _session(write=True) as c:
        doc_cur, old_cur = c.batch(
            ("SELECT id FROM docs WHERE board=%s AND slug=%s FOR UPDATE", (board, slug)),
            (
                "SELECT o.slug FROM docs o JOIN docs d ON o.superseded_by = d.id WHERE d.board=%s AND d.slug=%s "
                "ORDER BY o.slug",
                (board, slug),
            ),
        )
        row, replaced = doc_cur.fetchone(), [r["slug"] for r in old_cur]
        if row is None:
            raise _missing(slug, board)
        if replaced:
            names = ", ".join(map(repr, replaced))
            raise ValueError(f"doc {slug!r} replaces {names}: delete or change that first")
        c.batch(
            (
                "DELETE FROM doc_tasks WHERE doc_id=%s",
                (row["id"],),
            ),  # before the doc: its notify trigger reads the board
            ("DELETE FROM docs WHERE id=%s", (row["id"],)),  # the revisions go with it (cascade)
            last=True,
        )
    return {"ok": True, "board": board, "slug": slug}

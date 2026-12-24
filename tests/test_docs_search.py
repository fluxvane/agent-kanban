"""list_docs(q=...): the matching lines are picked inside Postgres, with the results str.lower() and str.splitlines()
would give on the whole body."""

import sys
import unittest
from contextlib import contextmanager
from unittest import mock

from agent_kanban import core as k
from agent_kanban.core import docs
from tests.helpers import TempDBTestCase

BODY = "\n".join(
    [
        "Kế hoạch ĐỒNG BỘ dữ liệu",
        "",
        "đồng bộ again, 100% done_now, C:\\temp\\x",
        "vertical\vtab, form\ffeed \x1c \x1d \x1e next\x85line \u2028 separator \u2029 end",
        "\tİstanbul and ISTANBUL and Istanbul, 5 \u212a, 3 \u212b, 2 \u2126, \u03f4, STRA\u1e9eE, Straße, STRASSE",
        "ΟΔΟΣ ΣΑΣ οδος οδοσ ΣΊΣΥΦΟΣ",
        "x" * 300 + " far Needle " + "y" * 300,
        "ǅ ǆ Ǆ ŉ ﬁ 计划 е\u0308 Ё",
        "đồng",
        "bộ đồng Đồng",
    ]
)
QUERIES = [
    "đồng", "ĐỒNG BỘ", "%", "_", "e_n", "\\", "\\t", "l", "k", "5 k", "å", "ω", "θ", "ß", "SS", "i", "i\u0307", "\u0307",
    "\u0307stan", "ist", "istanbul", "İ", "σ", "ς", "ΟΔΟΣ", "οδοσ", "Σ", "σίσυφος", "needle", "xxx", "ǆ", "ŉ", "ﬁ", "计",
    "ё", "e", " ", "\t", "\n", "tab", "line", "next", "end", "zzz", ",", "'", '"', "again, 100% done_now",
]  # fmt: skip


def whole_body_matches(body, q):
    """The definition: what _matches() finds when it reads every line."""
    return docs._matches(list(enumerate(body.splitlines(), 1)), q)


class TestSearch(TempDBTestCase):
    def test_the_lines_are_those_of_a_search_of_the_whole_text(self):
        k.write_doc("d", "A", body=BODY)
        stored = k.get_doc("d")["body"]
        with k._session(write=False) as c:
            for q in QUERIES:
                with self.subTest(q=q):
                    sql, args = docs._matching_lines(q)
                    lines = c.execute(f"SELECT {sql} AS lines FROM docs d", args).fetchone()["lines"]
                    self.assertEqual(docs._matches(lines or [], q), whole_body_matches(stored, q))
        found = k.list_docs(q="ĐỒNG")["docs"][0]["matches"]
        self.assertEqual([m["line"] for m in found], [1, 3, 17], "three at most, by line number")

    def test_no_body_leaves_postgres(self):
        k.write_doc("d", "A", body="needle\n" + "hay\n" * 10_000)
        real, rows = docs._session, []

        class Spy:
            def __init__(self, c):
                self.c = c

            def batch(self, *stmts, **kw):
                rows.extend(self.c.batch(*stmts)[1].fetchall())
                return self.c.batch(*stmts, **kw)

        @contextmanager
        def session(write):
            with real(write) as c:
                yield Spy(c)

        with mock.patch.object(docs, "_session", session):
            self.assertEqual(k.list_docs(q="needle")["docs"][0]["matches"], [{"line": 1, "text": "needle"}])
        self.assertLess(len(str([dict(r) for r in rows])), 1000)


class TestCapitals(unittest.TestCase):
    def test_every_capital_of_unicode_is_folded_like_python_does(self):
        """Python may learn new letters: _matching_lines() must know every capital whose lower() is one character."""
        for i in range(0x80, sys.maxunicode + 1):
            cap = chr(i)
            low = cap.lower()
            if low != cap and len(low) == 1 and cap != "Σ":
                self.assertIn(cap, docs._matching_lines(low)[1], hex(i))


if __name__ == "__main__":
    unittest.main()

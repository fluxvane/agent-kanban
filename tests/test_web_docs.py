"""The Docs tab: conditional answers of its API, and source-level pins."""

import re
import unittest
from pathlib import Path

from agent_kanban import core as k
from agent_kanban.auth import authz
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


class TestConditionalGet(TempDBTestCase):
    DOC = "/api/docs/plan?board=default"
    LIST = "/api/docs?board=default"
    REVISIONS = "/api/docs/plan/revisions?board=default"

    def setUp(self):
        super().setUp()
        self.clock = self.fake_clock()
        self.epic = k.add_task("epic", type="epic")["id"]
        self.child = k.add_task("child", parent_id=self.epic)["id"]
        k.write_doc("plan", "A", body="text " * 1000, tasks=[self.epic])
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def get(self, path, tag=None):
        status, headers, body = self.web.request("GET", path, headers={"If-None-Match": tag} if tag else None)
        return status, headers.get("ETag"), body, headers

    def test_an_unchanged_answer_is_304_without_a_body(self):
        for path in (self.DOC, self.LIST, self.LIST + "&q=text", self.REVISIONS, self.DOC + "&rev=1"):
            with self.subTest(path=path):
                status, tag, body, _ = self.get(path)
                self.assertEqual(status, 200)
                self.assertTrue(body)
                k.add_task("another task of the board")  # an event that wakes the page and changes nothing here
                status, again, body, headers = self.get(path, tag)
                self.assertEqual((status, again, body), (304, tag, b""))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(self.get(path, f'W/{tag}, "other"')[0], 304)
                self.assertEqual(self.get(path, '"other"')[0], 200)

    def test_whatever_the_page_shows_changes_the_tag(self):
        changes = {
            "text": lambda: k.write_doc("plan", "B", append="more"),
            "status": lambda: k.write_doc("plan", "B", status="archived"),
            "status of a linked task's child": lambda: k.update(self.child, "OWNER", status="done"),
            "title of a linked task's child": lambda: k.update(self.child, "OWNER", title="renamed"),
            "link": lambda: k.write_doc("plan", "B", tasks=[k.add_task("other")["id"]]),
            "age": lambda: self.clock.advance(86400),
        }
        for name, change in changes.items():
            with self.subTest(name):
                _, tag, before, _ = self.get(self.DOC)
                change()
                status, new, after, _ = self.get(self.DOC, tag)
                self.assertEqual(status, 200)
                self.assertNotEqual(tag, new)
                self.assertNotEqual(before, after)

    def test_a_deleted_doc_is_not_unchanged(self):
        _, tag, _, _ = self.get(self.DOC)
        with k._session(write=True) as c:
            c.execute("DELETE FROM docs")
        self.assertEqual(self.get(self.DOC, tag)[0], 400)


class TestTagsAreForOneReader(AuthzCase):
    PATH = "/api/docs/plan?board=alpha"

    def test_a_tag_never_confirms_more_than_its_reader_may_see(self):
        with authz.use(self.principals["viewer"]):
            secret = k.add_task("private", board="alpha")["id"]
            k.write_doc("plan", "W1", board="alpha", body="x", tasks=[secret])
        with WebServer() as web:

            def get(who, tag=None):
                h = {"Cookie": self.cookies[who], **({"If-None-Match": tag} if tag else {})}
                status, headers, body = web.request("GET", self.PATH, headers=h)
                return status, headers.get("ETag"), body

            status, mine, body = get("viewer")
            self.assertEqual((status, body["tasks"]), (200, [secret]))
            self.assertEqual(get("viewer", mine)[0], 304)
            status, theirs, body = get("editor", mine)
            self.assertEqual((status, body["tasks"]), (200, []), "the viewer's tag is not the editor's")
            self.assertNotEqual(mine, theirs)
            self.assertEqual(get("outsider", mine)[0], 404)
            self.assertEqual(web.request("GET", self.PATH, headers={"If-None-Match": mine})[0], 401)
            # what one reader sees changes without any write to the doc
            self.sql("UPDATE tasks SET user_id=%s WHERE id=%s", (self.users["editor"]["id"], secret))
            self.assertEqual(get("editor", theirs)[2]["tasks"], [secret])
            self.assertEqual(get("viewer", mine)[2]["tasks"], [])
            with self.as_system():
                authz.remove_member("alpha", self.users["viewer"]["id"])
            self.assertEqual(get("viewer", mine)[0], 404)


class TestPage(unittest.TestCase):
    def read(self, name):
        return (STATIC / name).read_text(encoding="utf-8")

    def test_every_read_can_be_answered_with_304(self):
        src = self.read("app-docs.js")
        self.assertGreater(src.count("apiTagged("), 4)
        self.assertNotRegex(src, r"\bapi\(")

    def test_unsaved_text_warns_before_the_page_closes(self):
        self.assertIn("if (docsUI.draft && docsUI.draft.dirty()) e.preventDefault();", self.read("app-docs.js"))

    def test_text_reaches_the_page_through_el_only(self):
        for name in ("app-docs.js", "app-repos.js"):
            src = self.read(name)
            self.assertNotRegex(src, r"innerHTML|insertAdjacentHTML|document\.write", name)
            self.assertNotRegex(src, r"""setAttribute\(["']style|[{,]\s*style:""", name)

    def test_loaded_after_what_it_uses(self):
        order = re.findall(r"/static/([a-z-]+\.js)", self.read("index.html"))
        for earlier in ("auth.js", "app-base.js", "mdfield.js", "app-state.js", "app-boards.js"):
            for later in ("app-docs.js", "app-repos.js"):
                self.assertLess(order.index(earlier), order.index(later))


if __name__ == "__main__":
    unittest.main()

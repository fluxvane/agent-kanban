"""structured links (PR/MR/doc) ."""

import json
import time
import unittest

from agent_kanban import core as k
from agent_kanban.core import links
from tests.helpers import TempDBTestCase


class TestParse(unittest.TestCase):
    def test_github_pr_url(self):
        out = links.parse("https://github.com/acme/widgets/pull/42")
        self.assertEqual(
            out,
            {
                "kind": "pr",
                "ref": "https://github.com/acme/widgets/pull/42",
                "label": "widgets#42",
                "url": "https://github.com/acme/widgets/pull/42",
            },
        )

    def test_gitlab_mr_url(self):
        out = links.parse("https://gitlab.com/grp/sub/be-app/-/merge_requests/1492")
        self.assertEqual(out["kind"], "mr")
        self.assertEqual(out["label"], "be-app!1492")
        self.assertEqual(out["url"], "https://gitlab.com/grp/sub/be-app/-/merge_requests/1492")

    def test_repo_mr_ref(self):
        out = links.parse("be-app!1492")
        self.assertEqual(out, {"kind": "mr", "ref": "be-app!1492", "label": "be-app!1492", "url": None})

    def test_repo_pr_ref(self):
        out = links.parse("webapp#17")
        self.assertEqual(out, {"kind": "pr", "ref": "webapp#17", "label": "webapp#17", "url": None})

    def test_other_url(self):
        out = links.parse("https://docs.example.com/some/page")
        self.assertEqual(out["kind"], "link")
        self.assertEqual(out["label"], "docs.example.com/some/page")
        self.assertEqual(out["url"], "https://docs.example.com/some/page")

    def test_other_url_label_truncated(self):
        out = links.parse("https://example.com/" + "x" * 100)
        self.assertLessEqual(len(out["label"]), 60)

    def test_plain_ref(self):
        out = links.parse("JIRA-123")
        self.assertEqual(out, {"kind": "ref", "ref": "JIRA-123", "label": "JIRA-123", "url": None})

    def test_jira_issue_url(self):
        url = "https://acme.atlassian.net/browse/PROJ-123"
        self.assertEqual(links.parse(url), {"kind": "jira", "ref": url, "label": "PROJ-123", "url": url})
        self.assertEqual(links.parse(url + "?focusedCommentId=1")["label"], "PROJ-123")

    def test_browse_urls_that_are_not_atlassian_jira_stay_plain_links(self):
        for url in (
            "https://acme.example.com/browse/PROJ-123",
            "https://acme.atlassian.net.evil.example/browse/PROJ-123",
            "http://acme.atlassian.net/browse/PROJ-123",
            "https://acme.atlassian.net/browse/proj-123",
        ):
            with self.subTest(url=url):
                self.assertEqual(links.parse(url)["kind"], "link")


class TestLinks(TempDBTestCase):
    def test_mrs_derived_from_stored_links(self):
        now = time.time()
        stored = [links.parse("be-app!1492"), links.parse("https://github.com/acme/widgets/pull/42")]
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO tasks(id,title,status,links,created_at,updated_at) VALUES (%s,%s,%s,%s,%s,%s)",
                (1, "with mrs", "todo", json.dumps(stored), now, now),
            )
        t = k.get_task(1)
        refs = [x["ref"] for x in t["links"]]
        self.assertIn("be-app!1492", refs)
        self.assertIn("https://github.com/acme/widgets/pull/42", refs)
        labels = {x["ref"]: x["label"] for x in t["links"]}
        self.assertEqual(labels["be-app!1492"], "be-app!1492")
        self.assertEqual(labels["https://github.com/acme/widgets/pull/42"], "widgets#42")
        self.assertEqual(t["mrs"], "be-app!1492,https://github.com/acme/widgets/pull/42")

    def test_update_mr_writes_mrs_and_links(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1492")
        got = k.get_task(t["id"])
        self.assertEqual(got["mrs"], "be-app!1492")
        self.assertEqual([x["ref"] for x in got["links"]], ["be-app!1492"])

    def test_update_link_writes_links_only(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", link="https://docs.example.com/spec")
        got = k.get_task(t["id"])
        self.assertEqual(got["mrs"], "")
        self.assertEqual([x["ref"] for x in got["links"]], ["https://docs.example.com/spec"])
        kinds = {e["kind"] for e in got["events"]}
        self.assertIn("link", kinds)

    def test_no_duplicate_links(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1492")
        k.update(t["id"], "MAIN", mr="be-app!1492")
        k.update(t["id"], "MAIN", link="be-app!1492")
        got = k.get_task(t["id"])
        self.assertEqual([x["ref"] for x in got["links"]], ["be-app!1492"])

    def test_link_redacted(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", link="see " + "glpat-" + "a" * 20)
        got = k.get_task(t["id"])
        self.assertNotIn("glpat", json.dumps(got["links"]))
        self.assertIn("[REDACTED", got["links"][0]["ref"])

    def test_list_tasks_have_links(self):
        k.add_task("x")
        self.assertIn("links", k.list_tasks()[0])


if __name__ == "__main__":
    unittest.main()

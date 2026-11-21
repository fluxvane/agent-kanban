"""/hooks/github and /hooks/gitlab: signature auth (fail closed), replay protection,
merged/closed/pipeline effects, close_from, races with the merge poller."""

import hashlib
import hmac
import json
import os
import threading
import time
import unittest
import uuid
from unittest import mock
from urllib.parse import urlencode

from agent_kanban import core as k
from agent_kanban.integrations import merge_poller, webhooks
from agent_kanban.storage import gc
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer

GH_URL = "https://github.com/acme/widgets/pull/42"
GL_URL = "https://gitlab.example.com/acme/gadgets/-/merge_requests/7"
# Test-only secrets, assembled at runtime (AGENTS.md rule 6).
GH_SECRET = "gh" + "-hook-" + "s3cret"
GL_SECRET = "gl" + "-hook-" + "t0ken"


def gh_sign(body, secret=GH_SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def gh_pr(action="closed", merged=True, url=GH_URL):
    return json.dumps({"action": action, "pull_request": {"merged": merged, "html_url": url, "state": "closed"}})


def gl_mr(action="merge", url=GL_URL, state="merged"):
    return json.dumps(
        {"object_kind": "merge_request", "object_attributes": {"action": action, "state": state, "url": url}}
    )


def gl_pipeline(status="success", url=GL_URL, mr_state="opened"):
    return json.dumps(
        {
            "object_kind": "pipeline",
            "object_attributes": {"status": status, "url": "https://gitlab.example.com/acme/gadgets/-/pipelines/9"},
            "merge_request": {"url": url, "state": mr_state},
        }
    )


class TestNormalizeUrl(unittest.TestCase):
    def test_table(self):
        gh = "github.com/acme/widgets/pull/42"
        gl = "gitlab.example.com/acme/gadgets/-/merge_requests/7"
        table = [
            ("https://github.com/acme/widgets/pull/42", gh),
            ("https://GitHub.com/acme/widgets/pull/42/", gh),  # host case, trailing slash
            ("http://github.com/acme/widgets/pull/42", gh),  # scheme is not part of the identity
            ("https://github.com:443/acme/widgets/pull/42", gh),  # default port
            ("https://github.com/acme/widgets/pull/42?diff=split#issuecomment-1", gh),
            ("https://github.com/acme/widgets/pull/42/files", gh),
            ("https://github.com/acme/widgets/pull/42/commits", gh),
            ("https://github.com/acme/widgets/pull/42/checks/", gh),
            ("https://github.com/Acme/Widgets/pull/42", gh),  # owner/repo are case-insensitive
            ("https://gitlab.example.com/acme/gadgets/-/merge_requests/7/diffs", gl),
            ("https://gitlab.example.com/acme/gadgets/-/merge_requests/7/pipelines?x=1", gl),
            ("https://user:pw@gitlab.example.com/acme/gadgets/-/merge_requests/7", gl),  # credentials dropped
            ("https://gitlab.example.com:8443/acme/gadgets/-/merge_requests/7", gl.replace(".com/", ".com:8443/")),
            # only a page *after the numeric id* is a tab; a repo that happens to be called "commits" is not
            ("https://github.com/acme/commits", "github.com/acme/commits"),
        ]
        for raw, want in table:
            self.assertEqual(webhooks.normalize_url(raw), want, raw)

    def test_not_a_url_is_none(self):
        for bad in ("", None, "acme/widgets!7", "ftp://github.com/a/b/pull/1", "https://", "https://[bad"):
            self.assertIsNone(webhooks.normalize_url(bad), bad)

    def test_different_prs_and_hosts_differ(self):
        a = webhooks.normalize_url("https://github.com/acme/widgets/pull/42")
        self.assertNotEqual(a, webhooks.normalize_url("https://github.com/acme/widgets/pull/421"))
        self.assertNotEqual(a, webhooks.normalize_url("https://github.example.com/acme/widgets/pull/42"))


class HookCase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        env = {"KANBAN_WEBHOOK_GITHUB_SECRET": GH_SECRET, "KANBAN_WEBHOOK_GITLAB_SECRET": GL_SECRET}
        self.enterContext(mock.patch.dict(os.environ, env))
        os.environ.pop("KANBAN_WEBHOOK_CLOSE_FROM", None)
        self.web = self.enterContext(WebServer())

    def task(self, status, url, **kw):
        t = k.add_task("ship it", lane="worker", status=status, assignee="W1", **kw)
        k.update(t["id"], "OWNER", link=url)
        return t["id"]

    def status_of(self, tid):
        return k.get_task(tid)["status"]

    def kinds(self, tid):
        return [(e["agent"], e["kind"], e["message"]) for e in k.get_task(tid)["events"]]

    def gh(self, body, *, event="pull_request", sig=None, delivery="new", ctype="application/json", extra=None):
        raw = body.encode() if isinstance(body, str) else body
        headers = {
            "Content-Type": ctype,
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": gh_sign(raw) if sig is None else sig,
        }
        if delivery:
            headers["X-GitHub-Delivery"] = str(uuid.uuid4()) if delivery == "new" else delivery
        headers.update(extra or {})
        headers = {k_: v for k_, v in headers.items() if v is not None}
        return self.web.request("POST", "/hooks/github", body=raw, headers=headers)

    def gl(self, body, *, token=GL_SECRET, delivery="new", ctype="application/json"):
        headers = {"Content-Type": ctype}
        if token is not None:
            headers["X-Gitlab-Token"] = token
        if delivery:
            headers["X-Gitlab-Event-UUID"] = str(uuid.uuid4()) if delivery == "new" else delivery
        return self.web.request("POST", "/hooks/gitlab", body=body.encode(), headers=headers)


class TestAuthentication(HookCase):
    def test_valid_github_signature_is_accepted(self):
        tid = self.task("review", GH_URL)
        status, _, body = self.gh(gh_pr())
        self.assertEqual((status, body), (200, {"closed": [tid]}))

    def test_every_github_auth_failure_is_the_same_401(self):
        tid = self.task("review", GH_URL)
        raw = gh_pr().encode()
        wrong_secret = gh_sign(raw, "not-" + GH_SECRET)
        tampered = gh_sign(raw)  # valid for `raw`, sent with a different body
        reserialized = json.dumps(json.loads(raw), indent=2).encode()
        attempts = {
            "wrong secret": self.gh(raw, sig=wrong_secret),
            "missing header": self.gh(raw, sig="", extra={"X-Hub-Signature-256": None}),
            "empty header": self.gh(raw, sig=""),
            "no sha256= prefix": self.gh(raw, sig=gh_sign(raw)[len("sha256=") :]),
            "sha1 style": self.gh(raw, sig="sha1=" + "0" * 40),
            "garbage": self.gh(raw, sig="sha256=zz"),
            "tampered body": self.gh(gh_pr(url="https://github.com/evil/repo/pull/1"), sig=tampered),
            "signed parsed-then-reserialized body": self.gh(reserialized, sig=gh_sign(raw)),
        }
        for name, (status, _, body) in attempts.items():
            self.assertEqual((status, body), (401, {"error": "unauthorized"}), name)
        self.assertEqual(self.status_of(tid), "review")

    def test_signature_is_checked_before_the_body_is_parsed(self):
        status, _, body = self.gh(b"{not json", sig="sha256=" + "0" * 64)
        self.assertEqual((status, body), (401, {"error": "unauthorized"}))

    def test_gitlab_token(self):
        tid = self.task("review", GL_URL)
        self.assertEqual(self.gl(gl_mr(), token="wrong")[0], 401)
        self.assertEqual(self.gl(gl_mr(), token="")[0], 401)
        self.assertEqual(self.gl(gl_mr(), token=None)[0], 401)
        self.assertEqual(self.gl(gl_mr(), token=GL_SECRET + "x")[0], 401)
        self.assertEqual(self.status_of(tid), "review")
        status, _, body = self.gl(gl_mr())
        self.assertEqual((status, body["closed"]), (200, [tid]))

    def test_unset_secret_rejects_everything_with_the_generic_401(self):
        tid_gh, tid_gl = self.task("review", GH_URL), self.task("review", GL_URL)
        for value in ("", "   "):
            with mock.patch.dict(
                os.environ, {"KANBAN_WEBHOOK_GITHUB_SECRET": value, "KANBAN_WEBHOOK_GITLAB_SECRET": value}
            ):
                for resp in (self.gh(gh_pr()), self.gh(gh_pr(), sig=""), self.gl(gl_mr()), self.gl(gl_mr(), token="")):
                    self.assertEqual((resp[0], resp[2]), (401, {"error": "unauthorized"}))
        self.assertEqual((self.status_of(tid_gh), self.status_of(tid_gl)), ("review", "review"))
        self.assertEqual(self.web.request("GET", "/nope")[0], 404)

    def test_one_provider_configured_does_not_enable_the_other(self):
        with mock.patch.dict(os.environ, {"KANBAN_WEBHOOK_GITLAB_SECRET": ""}):
            self.assertEqual(self.gl(gl_mr())[0], 401)
            self.assertEqual(self.gh(gh_pr())[0], 200)

    def test_secret_from_config_toml(self):
        os.makedirs(os.environ["KANBAN_HOME"], exist_ok=True)
        with open(os.path.join(os.environ["KANBAN_HOME"], "config.toml"), "w") as f:
            f.write('[webhook]\ngithub_secret = "from-toml-secret"\n')
        from agent_kanban import config

        config._reset_cache()
        self.addCleanup(config._reset_cache)
        with mock.patch.dict(os.environ, {"KANBAN_WEBHOOK_GITHUB_SECRET": ""}):
            raw = gh_pr().encode()
            self.assertEqual(self.gh(raw, sig=gh_sign(raw, "from-toml-secret"))[0], 200)
            self.assertEqual(self.gh(raw, sig=gh_sign(raw, GH_SECRET))[0], 401)

    def test_foreign_origin_is_refused_but_no_origin_is_normal(self):
        self.assertEqual(self.gh(gh_pr(), extra={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.gh(gh_pr())[0], 200)

    def test_oversized_body_is_413_before_authentication(self):
        status, _, _ = self.web.request(
            "POST",
            "/hooks/github",
            body=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": "2000000"},
        )
        self.assertEqual(status, 413)

    def test_malformed_json_is_400_only_after_authentication(self):
        raw = b"{not json"
        self.assertEqual(self.gh(raw)[0], 400)
        self.assertEqual(self.gh(b"[1, 2]")[0], 400)
        self.assertEqual(self.gh(raw, sig="sha256=bad")[0], 401)
        self.assertEqual(self.gl("{nope")[0], 400)
        self.assertEqual(self.gl("{nope", token="bad")[0], 401)

    def test_only_application_json_is_accepted_and_auth_comes_first(self):
        form = urlencode({"payload": gh_pr()}).encode()
        self.assertEqual(self.gh(form, ctype="application/x-www-form-urlencoded")[0], 415)
        self.assertEqual(self.gh(gh_pr(), ctype="text/plain")[0], 415)
        self.assertEqual(self.gh(gh_pr(), ctype="text/plain", sig="sha256=bad")[0], 401, "auth first")
        self.assertEqual(self.gl(gl_mr(), ctype="application/x-www-form-urlencoded")[0], 415)


class TestGithubEffects(HookCase):
    def test_merged_closes_review_and_waiting_ci_by_default(self):
        review = self.task("review", GH_URL)
        waiting = self.task("waiting_ci", GH_URL)
        status, _, body = self.gh(gh_pr())
        self.assertEqual(status, 200)
        self.assertCountEqual(body["closed"], [review, waiting])
        for tid in (review, waiting):
            self.assertEqual(self.status_of(tid), "done")
            kinds = self.kinds(tid)
            self.assertIn(("SYSTEM", "status:done", ""), kinds)
            self.assertIn(("SYSTEM", "merged", GH_URL), kinds)
        t = k.get_task(waiting)
        self.assertIsNone(t["lease_expires_at"], "leaving a leased status clears the lease like update() does")

    def test_only_tasks_in_close_from_are_closed(self):
        review = self.task("review", GH_URL)
        waiting = self.task("waiting_ci", GH_URL)
        with mock.patch.dict(os.environ, {"KANBAN_WEBHOOK_CLOSE_FROM": "review"}):
            self.assertEqual(self.gh(gh_pr())[2], {"closed": [review]})
        self.assertEqual(self.status_of(waiting), "waiting_ci")

    def test_task_that_moved_on_is_untouched(self):
        in_progress = self.task("in_progress", GH_URL)
        done = self.task("review", GH_URL)
        k.update(done, "OWNER", status="done")
        todo = k.add_task("unrelated", status="review")["id"]
        self.assertEqual(self.gh(gh_pr())[2], {"closed": []})
        self.assertEqual(self.status_of(in_progress), "in_progress")
        self.assertNotIn("merged", [kind for _, kind, _ in self.kinds(done)])
        self.assertEqual(self.status_of(todo["id"] if isinstance(todo, dict) else todo), "review")

    def test_closed_without_merge_leaves_the_status_and_leaves_a_note(self):
        tid = self.task("review", GH_URL)
        status, _, body = self.gh(gh_pr(merged=False))
        self.assertEqual(status, 200)
        self.assertEqual((body["closed"], body["noted"]), ([], [tid]))
        self.assertEqual(self.status_of(tid), "review")
        self.assertIn(("SYSTEM", "mr_closed", GH_URL), self.kinds(tid))

    def test_other_actions_and_events_are_ignored(self):
        tid = self.task("review", GH_URL)
        for resp in (
            self.gh(gh_pr(action="opened")),
            self.gh(gh_pr(action="synchronize")),
            self.gh("{}", event="ping"),
            self.gh(json.dumps({"action": "created"}), event="issue_comment"),
            self.gh(json.dumps({"action": "closed", "pull_request": {"merged": True}})),  # no url
            self.gh(json.dumps({"action": "closed", "pull_request": "x"})),
        ):
            self.assertEqual((resp[0], resp[2]), (200, {"status": "ignored"}))
        self.assertEqual(self.status_of(tid), "review")

    def test_merged_must_be_boolean_true(self):
        tid = self.task("review", GH_URL)
        self.gh(json.dumps({"action": "closed", "pull_request": {"merged": "true", "html_url": GH_URL}}))
        self.assertEqual(self.status_of(tid), "review")

    def test_unknown_url_is_a_noop_200(self):
        tid = self.task("review", GH_URL)
        status, _, body = self.gh(gh_pr(url="https://github.com/acme/widgets/pull/99"))
        self.assertEqual((status, body), (200, {"closed": []}))
        self.assertEqual(self.status_of(tid), "review")

    def test_link_variants_still_match(self):
        tid = self.task("review", "https://github.com/acme/widgets/pull/42/files?tab=1#diff-1")
        self.assertEqual(self.gh(gh_pr())[2], {"closed": [tid]})

    def test_response_never_echoes_payload_content(self):
        self.task("review", GH_URL)
        marker = "canary" + "-9f3a"
        payload = json.dumps(
            {"action": "closed", "pull_request": {"merged": True, "html_url": GH_URL, "title": marker, "body": marker}}
        )
        status, headers, body = self.gh(payload)
        self.assertNotIn(marker, json.dumps(body))


class TestReplay(HookCase):
    def test_a_repeated_delivery_id_is_a_duplicate_and_does_nothing(self):
        delivery = str(uuid.uuid4())
        self.assertEqual(self.gh(gh_pr(), delivery=delivery)[2], {"closed": []})  # nothing linked yet
        tid = self.task("review", GH_URL)
        status, _, body = self.gh(gh_pr(), delivery=delivery)
        self.assertEqual((status, body), (200, {"status": "duplicate"}))
        self.assertEqual(self.status_of(tid), "review")
        self.assertEqual(self.gh(gh_pr())[2], {"closed": [tid]}, "a new delivery id is processed")

    def test_gitlab_replay(self):
        delivery = str(uuid.uuid4())
        self.gl(gl_mr(), delivery=delivery)
        tid = self.task("review", GL_URL)
        self.assertEqual(self.gl(gl_mr(), delivery=delivery)[2], {"status": "duplicate"})
        self.assertEqual(self.status_of(tid), "review")

    def test_gitlab_prefers_the_retry_stable_idempotency_key(self):
        def send(event_uuid, idem):
            return self.web.request(
                "POST",
                "/hooks/gitlab",
                body=gl_mr().encode(),
                headers={
                    "Content-Type": "application/json",
                    "X-Gitlab-Token": GL_SECRET,
                    "X-Gitlab-Event-UUID": event_uuid,
                    "Idempotency-Key": idem,
                },
            )

        self.assertNotEqual(send("shared-uuid", "key-1")[2], {"status": "duplicate"})
        self.assertNotEqual(send("shared-uuid", "key-2")[2], {"status": "duplicate"}, "recursive hooks share the uuid")
        self.assertEqual(send("other-uuid", "key-1")[2], {"status": "duplicate"})

    def test_failed_processing_releases_the_delivery_so_the_retry_is_processed(self):
        tid = self.task("review", GH_URL)
        delivery = str(uuid.uuid4())
        with mock.patch.object(merge_poller, "close_merged", side_effect=RuntimeError("db hiccup")):
            with mock.patch("agent_kanban.server.runtime._write_line"):
                status, _, body = self.gh(gh_pr(), delivery=delivery)
        self.assertEqual((status, body), (500, {"error": "internal"}))
        self.assertEqual(self.gh(gh_pr(), delivery=delivery)[2], {"closed": [tid]})

    def test_missing_delivery_header_is_processed_without_replay_protection(self):
        tid = self.task("review", GH_URL)
        self.assertEqual(self.gh(gh_pr(), delivery=None)[2], {"closed": [tid]})

    def test_oversized_delivery_id_is_rejected(self):
        self.assertEqual(self.gh(gh_pr(), delivery="x" * 200)[0], 400)

    def test_gc_forgets_deliveries_older_than_seven_days(self):
        self.gh(gh_pr(), delivery="fresh")
        self.gh(gh_pr(), delivery="old")
        c = k.conn()
        try:
            c.execute(
                "UPDATE webhook_deliveries SET received_at=%s WHERE delivery_id='old'", (time.time() - 8 * 86400,)
            )
        finally:
            c.close()
        self.assertEqual(gc.run()["counts"]["old_webhook_deliveries"], 1)
        self.assertEqual(self.gh(gh_pr(), delivery="fresh")[2], {"status": "duplicate"})
        self.assertNotEqual(self.gh(gh_pr(), delivery="old")[2], {"status": "duplicate"})


class TestGitlabEffects(HookCase):
    def test_merge_action_closes_and_records_state(self):
        tid = self.task("review", GL_URL)
        k.sync_mr_state(tid, GL_URL, "opened", "running")
        status, _, body = self.gl(gl_mr())
        self.assertEqual((status, body["closed"], body["synced"]), (200, [tid], [tid]))
        self.assertEqual(self.status_of(tid), "done")
        self.assertIn(("SYSTEM", "merged", GL_URL), self.kinds(tid))
        link = [lnk for lnk in k.get_task(tid)["links"] if lnk["kind"] == "mr"][0]
        self.assertEqual((link["state"], link["pipeline_status"]), ("merged", "running"))

    def test_merge_hook_for_a_task_outside_close_from_only_records_state(self):
        tid = self.task("in_progress", GL_URL)
        self.assertEqual(self.gl(gl_mr())[2]["closed"], [])
        self.assertEqual(self.status_of(tid), "in_progress")
        self.assertEqual(k.get_task(tid)["links"][-1]["state"], "merged")

    def test_close_action_notes_and_keeps_the_status(self):
        tid = self.task("review", GL_URL)
        status, _, body = self.gl(gl_mr(action="close", state="closed"))
        self.assertEqual((status, body["closed"], body["noted"]), (200, [], [tid]))
        self.assertEqual(self.status_of(tid), "review")
        self.assertIn(("SYSTEM", "mr_closed", GL_URL), self.kinds(tid))

    def test_other_merge_request_actions_are_ignored(self):
        tid = self.task("review", GL_URL)
        for action, state in (("open", "opened"), ("update", "opened"), ("approved", "opened"), ("reopen", "opened")):
            self.assertEqual(self.gl(gl_mr(action=action, state=state))[2], {"status": "ignored"}, action)
        self.assertEqual(self.gl(gl_mr(action="merge", state="opened"))[2], {"status": "ignored"})
        self.assertEqual(self.status_of(tid), "review")

    def test_pipeline_hook_updates_pipeline_status_and_keeps_the_state(self):
        tid = self.task("waiting_ci", GL_URL)
        k.sync_mr_state(tid, GL_URL, "opened", "running")
        status, _, body = self.gl(gl_pipeline("failed"))
        self.assertEqual((status, body), (200, {"closed": [], "synced": [tid]}))
        link = [lnk for lnk in k.get_task(tid)["links"] if lnk["kind"] == "mr"][0]
        self.assertEqual((link["state"], link["pipeline_status"]), ("opened", "failed"))
        self.assertEqual(self.status_of(tid), "waiting_ci")
        self.gl(gl_pipeline("success"))
        link = [lnk for lnk in k.get_task(tid)["links"] if lnk["kind"] == "mr"][0]
        self.assertEqual(link["pipeline_status"], "success")

    def test_pipeline_hook_without_merge_request_or_unknown_mr_is_a_noop(self):
        tid = self.task("waiting_ci", GL_URL)
        branch_pipeline = json.dumps({"object_kind": "pipeline", "object_attributes": {"status": "success"}})
        self.assertEqual(self.gl(branch_pipeline)[2], {"status": "ignored"})
        other = gl_pipeline(url="https://gitlab.example.com/acme/gadgets/-/merge_requests/8")
        self.assertEqual(self.gl(other)[2], {"closed": [], "synced": []})
        self.assertEqual(k.get_task(tid)["links"][-1].get("pipeline_status", ""), "")

    def test_other_gitlab_events_are_ignored(self):
        self.task("review", GL_URL)
        self.assertEqual(self.gl(json.dumps({"object_kind": "push"}))[2], {"status": "ignored"})


class TestRaceWithThePoller(HookCase):
    def test_poller_and_webhook_racing_on_one_task_close_it_once(self):
        tid = self.task("review", GH_URL)
        results, barrier = [], threading.Barrier(5)

        def poller():
            barrier.wait(HANG_GUARD_SECS)
            results.append(merge_poller.close_merged(tid, GH_URL))

        def hook():
            barrier.wait(HANG_GUARD_SECS)
            results.append(self.gh(gh_pr())[2]["closed"] == [tid])

        threads = [threading.Thread(target=poller) for _ in range(3)] + [threading.Thread(target=hook)] * 0
        threads += [threading.Thread(target=hook), threading.Thread(target=hook)]
        [t.start() for t in threads]
        [t.join(HANG_GUARD_SECS) for t in threads]
        self.assertEqual(results.count(True), 1, results)
        self.assertEqual(self.status_of(tid), "done")
        self.assertEqual([kind for _, kind, _ in self.kinds(tid)].count("merged"), 1)

    def test_the_poller_stays_a_working_fallback(self):
        tid = self.task("review", GL_URL)
        k.sync_mr_state(tid, GL_URL, "merged", "success")
        self.assertEqual(merge_poller.poll(), 1)
        self.assertEqual(self.status_of(tid), "done")
        self.assertEqual(self.gl(gl_mr())[2]["closed"], [], "the webhook arriving late finds nothing to do")


if __name__ == "__main__":
    unittest.main()

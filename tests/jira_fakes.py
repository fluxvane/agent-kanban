"""A fake Atlassian client and token store for the Jira tests.

`FakeJira` stands in for `integrations/jira.py`: the same function names and arguments, every call
recorded, answers taken from plain attributes. `JiraFixture` wires it into core/jira.py (and the push job)
through their `_client()` / `_token()` seams and switches the Jira feature on, so no Atlassian app,
encryption key or network is needed. Tokens are assembled at runtime and never look like real ones.
"""

from unittest import mock

from agent_kanban.core import jira as jira_core
from tests.authz_helpers import AuthzCase

CLOUD = "11111111-2222-3333-4444-555555555555"
OTHER_CLOUD = "99999999-8888-7777-6666-555555555555"
SITE = "https://acme.atlassian.net"


def fake_token(user_id):
    return "at_" + "x" * 30 + str(user_id)


class FakeJiraError(Exception):
    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class FakeJira:
    JiraError = FakeJiraError

    def __init__(self):
        self.calls = []
        self.fail = {}  # function name -> FakeJiraError to raise
        self.project_list = [{"id": "1", "key": "PROJ", "name": "Project"}]
        self.status_list = [
            {"id": "10", "name": "To Do", "category": "new"},
            {"id": "21", "name": "In Review", "category": "indeterminate"},
            {"id": "31", "name": "Done", "category": "done"},
            {"id": "41", "name": "Won't Do", "category": "done"},
        ]
        self.issues = {
            "PROJ-1": {
                "key": "PROJ-1",
                "summary": "Fix the login page",
                "description": "Steps:\n1. open /login",
                "status": {"id": "10", "name": "To Do"},
                "issuetype": "Bug",
            }
        }
        # transition id -> target status; Done (31) is reachable from To Do
        self.transition_list = [
            {"id": "5", "name": "Start review", "to": {"id": "21", "name": "In Review"}},
            {"id": "7", "name": "Finish", "to": {"id": "31", "name": "Done"}},
            {"id": "9", "name": "Drop", "to": {"id": "41", "name": "Won't Do"}},
        ]

    def _rec(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def names(self):
        return [c[0] for c in self.calls]

    def configured(self):
        return True

    def projects(self, at, cloud_id, *, http=None):
        self._rec("projects", at, cloud_id)
        return list(self.project_list)

    def statuses(self, at, cloud_id, project_key, *, http=None):
        self._rec("statuses", at, cloud_id, project_key)
        return list(self.status_list)

    def issue(self, at, cloud_id, key, *, site_url=None, http=None):
        self._rec("issue", at, cloud_id, key)
        if key not in self.issues:
            raise FakeJiraError("http_404")
        out = dict(self.issues[key])
        out["url"] = f"{site_url.rstrip('/')}/browse/{out['key']}" if site_url else None
        return out

    def transitions(self, at, cloud_id, key, *, http=None):
        self._rec("transitions", at, cloud_id, key)
        return list(self.transition_list)

    def transition(self, at, cloud_id, key, transition_id, *, http=None):
        self._rec("transition", at, cloud_id, key, transition_id)
        for t in self.transition_list:
            if t["id"] == transition_id and key in self.issues:
                self.issues[key]["status"] = dict(t["to"])

    def comment(self, at, cloud_id, key, text, links=(), *, http=None):
        self._rec("comment", at, cloud_id, key, text, list(links))
        return "c1"


class JiraFixture(AuthzCase):
    """AuthzCase with the Jira feature on, a FakeJira client, and Jira accounts for `self.connected` users
    (all signed-in users by default, every one on site CLOUD; `self.clouds` overrides per user id)."""

    def setUp(self):
        super().setUp()
        self.jira = FakeJira()
        self.connected = {u["id"] for u in self.users.values()}
        self.clouds = {}
        self.token_calls = []
        self.jira_on = True
        for target, value in (
            ("_client", lambda: self.jira),
            ("_token", self._fake_access_token),
            ("enabled", lambda: self.jira_on),
        ):
            p = mock.patch.object(jira_core, target, value)
            p.start()
            self.addCleanup(p.stop)

    def _fake_access_token(self, user_id):
        self.token_calls.append(user_id)
        if user_id not in self.connected:
            return None
        return fake_token(user_id), self.clouds.get(user_id, CLOUD)

    def add_account_row(self, user_id, cloud_id=CLOUD, site_url=SITE):
        """A jira_accounts row (no real ciphertext): what core reads directly (site_url, cloud_id)."""
        self.sql(
            "INSERT INTO jira_accounts(user_id, cloud_id, site_url, account_id, created_at, updated_at) "
            "VALUES(%s,%s,%s,%s,0,0) ON CONFLICT (user_id) DO UPDATE SET cloud_id=EXCLUDED.cloud_id, "
            "site_url=EXCLUDED.site_url",
            (user_id, cloud_id, site_url, f"acc-{user_id}"),
        )

    def map_board(self, board="alpha", status_map=None, comment_on_done=True, cloud_id=CLOUD, project_key="PROJ"):
        """Write a board_jira row directly (no Jira calls)."""
        import json
        import time

        status_map = status_map or {"done": {"id": "31", "name": "Done"}}
        self.sql(
            "INSERT INTO board_jira(board, cloud_id, project_key, status_map, comment_on_done, updated_at) "
            "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT (board) DO UPDATE SET status_map=EXCLUDED.status_map, "
            "cloud_id=EXCLUDED.cloud_id, comment_on_done=EXCLUDED.comment_on_done",
            (board, cloud_id, project_key, json.dumps(status_map), comment_on_done, time.time()),
        )

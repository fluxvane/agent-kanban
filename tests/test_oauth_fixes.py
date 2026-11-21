"""Regressions for the OAuth refresh-token reuse detection.

A spent refresh token must be recognised no matter how many rotations ago it was spent, and the
grant it belongs to must die with it. `oauth_grants.prev_refresh_hash` holds one generation only,
so a replay of an older token used to be refused without revoking anything: the theft went on
unnoticed.
"""

import base64
import hashlib
import secrets
import urllib.parse

from agent_kanban.auth import identity, oauth
from agent_kanban.storage import db
from tests.helpers import TempDBTestCase

CB = "http://127.0.0.1:8976/callback"


def pkce():
    """A PKCE verifier and its S256 challenge, fresh per call."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class ReuseCase(TempDBTestCase):
    """One registered client with a live grant."""

    def setUp(self):
        super().setUp()
        self.clock = self.fake_clock()
        self.user = identity.upsert_user("acme", "iss", "sub-1", "u@example.com", "User")
        self.client_id = oauth.register("test client", [CB])["client_id"]
        self.tokens = self.grant()

    def grant(self):
        """A new grant: authorize -> consent -> code exchange."""
        verifier, challenge = pkce()
        raw = oauth.start_request(
            {"client_id": self.client_id, "redirect_uri": CB, "code_challenge": challenge, "state": "st"}
        )
        url = oauth.decide(raw, self.user["id"], True, "worker")
        code = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["code"][0]
        return oauth.exchange_code(self.client_id, code, CB, verifier)

    def sql(self, query, args=None):
        with db.session("read") as c:
            return [dict(r) for r in c.execute(query, args)]

    def live_grants(self):
        return self.sql("SELECT count(*) AS n FROM oauth_grants WHERE revoked_at IS NULL")[0]["n"]

    def live_tokens(self):
        return self.sql("SELECT count(*) AS n FROM api_tokens WHERE revoked_at IS NULL")[0]["n"]

    def spent(self):
        return self.sql("SELECT count(*) AS n FROM oauth_refresh_used")[0]["n"]


class TestSpentTokenReuse(ReuseCase):
    def test_a_token_spent_two_rotations_ago_revokes_the_grant(self):
        first = self.tokens["refresh_token"]
        second = oauth.refresh(self.client_id, first)["refresh_token"]
        third = oauth.refresh(self.client_id, second)["refresh_token"]
        self.assertNotEqual(first, third)

        # the attacker replays the first token: it was spent two rotations ago
        with self.assertRaises(oauth.OAuthError) as err:
            oauth.refresh(self.client_id, first)
        self.assertEqual(err.exception.error, "invalid_grant")
        # the whole grant is dead, not only this request
        self.assertEqual(self.live_grants(), 0)
        self.assertEqual(self.live_tokens(), 0)
        # ...and the token the client holds now dies with it
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh(self.client_id, third)

    def test_the_token_of_the_last_rotation_is_only_refused_inside_the_grace_window(self):
        first = self.tokens["refresh_token"]
        oauth.refresh(self.client_id, first)
        # another process of the same client raced us with the old token
        with self.assertRaises(oauth.OAuthError) as err:
            oauth.refresh(self.client_id, first)
        self.assertEqual(err.exception.error, "invalid_grant")
        self.assertEqual(self.live_grants(), 1)
        # after the grace window the reuse is a leak
        self.clock.advance(oauth.REUSE_GRACE_SECS + 1)
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh(self.client_id, first)
        self.assertEqual(self.live_grants(), 0)

    def test_the_history_of_spent_tokens_stays_bounded(self):
        token = self.tokens["refresh_token"]
        for _ in range(oauth.USED_HISTORY_MAX + 4):
            token = oauth.refresh(self.client_id, token)["refresh_token"]
        oauth.purge_expired()
        self.assertLessEqual(self.spent(), oauth.USED_HISTORY_MAX)

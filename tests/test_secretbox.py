"""auth.secretbox — AES-GCM key ring, AAD binding, fail-closed enabled()."""

import base64
import os
import unittest

from agent_kanban import config
from agent_kanban.auth import secretbox


def _b64key(byte):
    return base64.urlsafe_b64encode(bytes([byte]) * 32).decode().rstrip("=")


K1 = _b64key(1)
K2 = _b64key(2)


class EnvTestCase(unittest.TestCase):
    """Isolated KANBAN_ENCRYPTION_KEYS + KANBAN_HOME (no DB needed)."""

    ENV_VARS = ("KANBAN_ENCRYPTION_KEYS", "KANBAN_HOME")

    def setUp(self):
        self._old_env = {v: os.environ.get(v) for v in self.ENV_VARS}
        os.environ.pop("KANBAN_ENCRYPTION_KEYS", None)
        import tempfile

        self._tmpdir = tempfile.mkdtemp(prefix="ak_sb_")
        os.environ["KANBAN_HOME"] = os.path.join(self._tmpdir, "home")
        config._reset_cache()

    def tearDown(self):
        for var, old in self._old_env.items():
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old
        config._reset_cache()
        import shutil

        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def set_keys(self, value):
        if value is None:
            os.environ.pop("KANBAN_ENCRYPTION_KEYS", None)
        else:
            os.environ["KANBAN_ENCRYPTION_KEYS"] = value


try:
    secretbox._aesgcm()
    HAVE_CRYPTO = True
except secretbox.SecretboxError:
    HAVE_CRYPTO = False

needs_crypto = unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")


class TestKeyRing(EnvTestCase):
    def test_unset_raises_not_configured(self):
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.keys()
        self.assertFalse(secretbox.enabled())

    def test_valid_single_key(self):
        self.set_keys(f"k1:{K1}")
        ring = secretbox.keys()
        self.assertEqual(list(ring), ["k1"])
        self.assertEqual(len(ring["k1"]), 32)
        self.assertTrue(secretbox.enabled() or not HAVE_CRYPTO)

    def test_key_ids_restricted(self):
        for kid in ("Bad", "k_1", "k" * 17, ""):
            self.set_keys(f"{kid}:{K1}")
            with self.assertRaises(secretbox.SecretboxError, msg=kid):
                secretbox.keys()
            self.assertFalse(secretbox.enabled())
        self.set_keys("k1")  # no colon at all
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.keys()

    def test_duplicate_kid_rejected(self):
        self.set_keys(f"k1:{K1},k1:{K2}")
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.keys()

    def test_wrong_key_length_rejected(self):
        short = base64.urlsafe_b64encode(b"x" * 16).decode()
        self.set_keys(f"k1:{short}")
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.keys()
        self.assertFalse(secretbox.enabled())

    def test_bad_base64_rejected(self):
        self.set_keys("k1:!!!not-base64!!!")
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.keys()

    def test_env_whitespace_tolerated(self):
        self.set_keys(f"  k1:{K1} ,  k2:{K2}  ")
        self.assertEqual(list(secretbox.keys()), ["k1", "k2"])


@needs_crypto
class TestSealOpen(EnvTestCase):
    def test_round_trip(self):
        self.set_keys(f"k1:{K1}")
        blob = secretbox.seal("rt_secret", "jira:1:refresh")
        v, kid, _ = blob.split(":", 2)
        self.assertEqual((v, kid), ("v1", "k1"))
        self.assertNotIn("rt_secret", blob)
        self.assertEqual(secretbox.open_(blob, "jira:1:refresh"), "rt_secret")

    def test_an_empty_secret_round_trips(self):
        self.set_keys(f"k1:{K1}")
        blob = secretbox.seal("", "jira:1:refresh")
        self.assertEqual(secretbox.open_(blob, "jira:1:refresh"), "")

    def test_aad_mismatch_fails(self):
        self.set_keys(f"k1:{K1}")
        blob = secretbox.seal("rt_secret", "jira:1:refresh")
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.open_(blob, "jira:2:refresh")

    def test_wrong_key_fails_fixed_message(self):
        self.set_keys(f"k1:{K1}")
        blob = secretbox.seal("rt_secret", "aad")
        self.set_keys(f"k1:{K2}")
        with self.assertRaises(secretbox.SecretboxError) as cm:
            secretbox.open_(blob, "aad")
        self.assertEqual(str(cm.exception), "cannot open sealed secret")

    def test_unknown_kid_fails_fixed_message(self):
        self.set_keys(f"k1:{K1}")
        blob = secretbox.seal("x", "aad").replace("v1:k1:", "v1:k9:", 1)
        with self.assertRaises(secretbox.SecretboxError) as cm:
            secretbox.open_(blob, "aad")
        self.assertEqual(str(cm.exception), "cannot open sealed secret")

    def test_bad_format_fails_fixed_message(self):
        self.set_keys(f"k1:{K1}")
        for blob in ("", "nope", "v2:k1:aaaa", "v1:k1:!!!", "v1:k1:" + base64.urlsafe_b64encode(b"short").decode()):
            with self.assertRaises(secretbox.SecretboxError, msg=blob):
                secretbox.open_(blob, "aad")

    def test_disabled_seal_raises(self):
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.seal("x", "aad")

    def test_key_ring_rotation(self):
        self.set_keys(f"k1:{K1}")
        old_blob = secretbox.seal("old", "aad")
        self.set_keys(f"k2:{K2},k1:{K1}")  # rotate: new kid encrypts, old still decrypts
        new_blob = secretbox.seal("new", "aad")
        self.assertEqual(new_blob.split(":", 2)[1], "k2")
        self.assertEqual(secretbox.open_(old_blob, "aad"), "old")
        self.assertEqual(secretbox.open_(new_blob, "aad"), "new")
        # dropping k1 makes old blobs unreadable
        self.set_keys(f"k2:{K2}")
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.open_(old_blob, "aad")

    def test_nonce_is_random(self):
        self.set_keys(f"k1:{K1}")
        b1 = secretbox.seal("same", "aad")
        b2 = secretbox.seal("same", "aad")
        self.assertNotEqual(b1, b2)

    def test_toml_config_used_when_env_unset(self):
        home = os.environ["KANBAN_HOME"]
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "config.toml"), "w") as f:
            f.write(f'[crypto]\nkeys = "k1:{K1}"\n')
        config._reset_cache()
        blob = secretbox.seal("x", "aad")
        self.assertEqual(secretbox.open_(blob, "aad"), "x")


if __name__ == "__main__":
    unittest.main()

"""config.toml + env settings, database URL resolution.
Roles from config."""

import os
import unittest

from agent_kanban import config
from agent_kanban.core.transitions import role_of
from agent_kanban.storage import db
from tests.helpers import TempDBTestCase


class TestConfig(TempDBTestCase):
    def _write_toml(self, text):
        os.makedirs(os.environ["KANBAN_HOME"], exist_ok=True)
        path = os.path.join(os.environ["KANBAN_HOME"], "config.toml")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_storage_database_url_in_config(self):
        # KANBAN_DATABASE_URL env > [storage] database_url in config.toml > None
        from_toml = "postgresql://u@example.invalid:5432/fromtoml"
        self._write_toml(f'[storage]\ndatabase_url = "{from_toml}"\n')
        saved = os.environ.pop("KANBAN_DATABASE_URL")
        try:
            self.assertEqual(config.database_url(), from_toml)
            self.assertEqual(db.url(), from_toml)
        finally:
            os.environ["KANBAN_DATABASE_URL"] = saved
        self.assertEqual(config.database_url(), saved)

    def test_env_beats_toml_beats_default(self):
        self._write_toml("[server]\nport = 9999\n[defaults]\nlease_secs = 42\n")
        self.assertEqual(config.setting("server", "port", 8765, env="KANBAN_PORT"), 9999)
        self.assertEqual(config.setting("defaults", "lease_secs", 1200, env="KANBAN_LEASE_SECS"), 42)
        old = os.environ.get("KANBAN_PORT")
        os.environ["KANBAN_PORT"] = "1111"
        try:
            self.assertEqual(config.setting("server", "port", 8765, env="KANBAN_PORT"), 1111)
        finally:
            if old is None:
                os.environ.pop("KANBAN_PORT", None)
            else:
                os.environ["KANBAN_PORT"] = old

    def test_default_when_no_toml(self):
        self.assertEqual(config.setting("server", "port", 8765, env="KANBAN_PORT"), 8765)
        self.assertEqual(config.setting("defaults", "lease_secs", 1200, env="KANBAN_LEASE_SECS"), 1200)

    def test_broken_toml_raises_with_path(self):
        path = self._write_toml("this is [not = valid toml\n")
        with self.assertRaises(ValueError) as cm:
            config.load()
        self.assertIn(path, str(cm.exception))

    def test_no_database_configured(self):
        saved = os.environ.pop("KANBAN_DATABASE_URL")
        try:
            self.assertIsNone(config.database_url())
            with self.assertRaises(db.DatabaseConfigError) as cm:
                db.url()
            self.assertIn("KANBAN_DATABASE_URL", str(cm.exception))
        finally:
            os.environ["KANBAN_DATABASE_URL"] = saved


class TestRolesFromConfig(TempDBTestCase):
    def tearDown(self):
        config._reset_cache()
        super().tearDown()

    def _write_toml(self, text):
        os.makedirs(os.environ["KANBAN_HOME"], exist_ok=True)
        path = os.path.join(os.environ["KANBAN_HOME"], "config.toml")
        with open(path, "w") as f:
            f.write(text)
        config._reset_cache()

    def test_default_roles(self):
        self.assertEqual(role_of("MAIN"), "orchestrator")
        self.assertEqual(role_of("owner"), "owner")
        self.assertEqual(role_of("W1"), "worker")

    def test_configured_list_replaces_default(self):
        self._write_toml('[roles]\norchestrator = ["LEAD"]\n')
        self.assertEqual(role_of("lead"), "orchestrator")
        self.assertEqual(role_of("MAIN"), "worker")


if __name__ == "__main__":
    unittest.main()


class TestVersion(unittest.TestCase):
    def test_version_consistent(self):
        import tomllib
        from pathlib import Path

        import agent_kanban

        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        with open(pyproject, "rb") as f:
            version = tomllib.load(f)["project"]["version"]
        self.assertEqual(version, agent_kanban.__version__)

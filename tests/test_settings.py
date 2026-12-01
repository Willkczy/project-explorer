import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from project_explorer.core import access, server, settings

POLICY = {
    "version": 1,
    "name": "settings-test",
    "allowed_directories": ["src"],
    "allowed_files": [],
    "allowed_extensions": [".py"],
    "excluded_directories": [],
}


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Start every test as before first use, so the environment is read again; restore afterwards.
        for name in ("_root", "_policy", "_worktree_mounts"):
            patcher = patch.object(settings, name, settings._UNSET)
            patcher.start()
            self.addCleanup(patcher.stop)

    def environment(self, **values):
        cleared = {key: value for key, value in os.environ.items() if not key.startswith("PROJECT_")}
        return patch.dict(os.environ, {**cleared, **values}, clear=True)

    def test_values_come_from_the_environment_on_first_use(self):
        policy = self.root / "policy.json"
        policy.write_text(json.dumps(POLICY))
        mounts = '[["/host/worktrees", "/worktrees/0"]]'
        with self.environment(
            PROJECT_ROOT=str(self.root), PROJECT_POLICY_FILE=str(policy), PROJECT_WORKTREE_MOUNTS=mounts
        ):
            settings.load()
        # Loaded once: the environment is not read again.
        self.assertEqual(settings.root(), self.root)
        self.assertEqual(settings.policy().name, "settings-test")
        self.assertEqual(len(settings.worktree_mounts()), 1)

    def test_without_a_policy_file_only_the_global_rules_apply(self):
        with self.environment(PROJECT_ROOT=str(self.root)):
            self.assertIsNone(settings.policy())
            self.assertTrue(access.is_allowed_file("anywhere/app.py"))
            self.assertFalse(access.is_allowed_file(".env"))

    def test_a_missing_or_invalid_root_is_refused(self):
        with self.environment(), self.assertRaisesRegex(RuntimeError, "PROJECT_ROOT is not set"):
            settings.root()
        file = self.root / "file.txt"
        file.write_text("x")
        with self.environment(PROJECT_ROOT=str(file)), self.assertRaisesRegex(ValueError, "must be a directory"):
            settings.root()
        with self.environment(PROJECT_ROOT=str(self.root / "missing")), self.assertRaises(OSError):
            settings.root()

    def test_a_policy_that_fails_to_load_is_never_replaced_by_no_policy(self):
        broken = self.root / "policy.json"
        broken.write_text("{not json")
        with self.environment(PROJECT_ROOT=str(self.root), PROJECT_POLICY_FILE=str(broken)):
            for _ in range(2):  # the failure is not cached as "no policy"
                with self.assertRaises(ValueError):
                    settings.policy()
                with self.assertRaises(ValueError):
                    access.is_allowed_file("src/app.py")
        with self.environment(PROJECT_ROOT=str(self.root), PROJECT_POLICY_FILE=str(self.root / "missing.json")):
            with self.assertRaises(OSError):
                access.is_allowed_file("src/app.py")

    def test_the_server_loads_its_settings_before_it_serves(self):
        broken = self.root / "policy.json"
        broken.write_text(json.dumps({**POLICY, "allowed_directories": ["."]}))
        with self.environment(PROJECT_ROOT=str(self.root), PROJECT_POLICY_FILE=str(broken)):
            with patch.object(server.mcp, "run") as run, self.assertRaises(ValueError):
                server.main()
        run.assert_not_called()

    def test_override_restores_the_previous_values(self):
        with settings.override(root=self.root, policy=None, worktree_mounts=()):
            with settings.override(root=self.root / "inner"):
                self.assertEqual(settings.root(), self.root / "inner")
            self.assertEqual(settings.root(), self.root)

    def test_the_tool_surface_imports_without_a_repository(self):
        # The host imports the tools and the access rules; neither may need PROJECT_ROOT.
        environment = {key: value for key, value in os.environ.items() if not key.startswith("PROJECT_")}
        code = (
            "from project_explorer.core import access, tools\n"
            "from project_explorer.bridge import app\n"
            "assert len(tools.TOOLS) == 11\n"
            "assert access.file_allowed('src/app.py', None)\n"
        )
        subprocess.run([sys.executable, "-P", "-c", code], env=environment, check=True, timeout=60)


if __name__ == "__main__":
    unittest.main()

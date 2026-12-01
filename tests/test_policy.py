import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from project_explorer.core import access, git, settings
from project_explorer.core.policy import ProjectPolicy


def source_policy():
    return {
        "version": 1,
        "name": "test-project",
        "allowed_directories": ["backend/app", "frontend/src"],
        "allowed_files": ["README.md", "frontend/package.json"],
        "allowed_extensions": [".py", ".tsx"],
        "excluded_directories": ["data", "uploads", "traces"],
    }


class ProjectPolicyTests(unittest.TestCase):
    def test_source_and_parent_directories_are_allowed(self):
        policy = ProjectPolicy.from_dict(source_policy())
        for path in (".", "backend", "backend/app", "backend/app/core", "frontend"):
            self.assertTrue(policy.allows_directory(path), path)
        for path in ("backend/app/main.py", "frontend/src/page.tsx", "README.md", "frontend/package.json"):
            self.assertTrue(policy.allows_file(path), path)

    def test_runtime_fixtures_and_unapproved_formats_are_denied(self):
        policy = ProjectPolicy.from_dict(source_policy())
        for path in (
            "data/resume.txt",
            "backend/app/data/resume.py",
            "backend/app/traces/run.py",
            "backend/app/config.json",
            "frontend/data/uploads/test.py",
            "tests/fixture.py",
        ):
            self.assertFalse(policy.allows_file(path), path)
        self.assertFalse(policy.allows_directory("backend/app/data"))
        self.assertFalse(policy.allows_directory("data"))

    def test_global_secret_rules_cannot_be_overridden(self):
        value = source_policy()
        value["allowed_files"] += [".env", "passwords.txt", ".git/config"]
        with settings.override(policy=ProjectPolicy.from_dict(value)):
            for path in (".env", "passwords.txt", ".git/config"):
                self.assertFalse(access.is_allowed_file(path), path)

    def test_typescript_module_files_follow_the_policy_extensions(self):
        value = source_policy()
        value["allowed_extensions"] += [".mts"]
        with settings.override(policy=ProjectPolicy.from_dict(value)):
            self.assertTrue(access.is_allowed_file("frontend/src/session.mts"))
            self.assertFalse(access.is_allowed_file("frontend/src/config.cts"))

    def test_malformed_or_broad_policy_is_rejected(self):
        for change in (
            {"version": True},
            {"unknown": True},
            {"allowed_directories": ["."]},
            {"allowed_files": ["/etc/passwd"]},
            {"allowed_files": ["../outside.py"]},
            {"allowed_directories": ["backend/*"]},
            {"allowed_directories": [], "allowed_files": []},
        ):
            value = copy.deepcopy(source_policy())
            value.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                ProjectPolicy.from_dict(value)

    def test_policy_file_symlink_is_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "policy.json").write_text(json.dumps(source_policy()))
            (root / "link.json").symlink_to(root / "policy.json")
            with self.assertRaises(OSError):
                ProjectPolicy.load(root / "link.json")

    def test_git_status_uses_only_source_pathspecs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(["git", "init", "-q", "--template=", str(root)], env=env, check=True)
            (root / "backend/app").mkdir(parents=True)
            (root / "backend/app/main.py").write_text("safe = True\n")
            (root / "data").mkdir()
            (root / "data/resume.py").write_text("SYNTHETIC_EXCLUDED_CANARY\n")
            with settings.override(root=root, policy=ProjectPolicy.from_dict(source_policy())):
                result = git.get_git_status_data()
            self.assertEqual([entry["path"] for entry in result["entries"]], ["backend/app/main.py"])


if __name__ == "__main__":
    unittest.main()

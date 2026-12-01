"""Shared by the tests: a temporary Git repository, and the server settings pointed at it."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from project_explorer.core import settings

GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_AUTHOR_NAME="Test",
    GIT_AUTHOR_EMAIL="test@example.com",
    GIT_COMMITTER_NAME="Test",
    GIT_COMMITTER_EMAIL="test@example.com",
)


def use_settings(test, root, policy=None, worktree_mounts=()):
    """Point the server at root under policy until the test ends."""
    context = settings.override(root=root, policy=policy, worktree_mounts=worktree_mounts)
    context.__enter__()
    test.addCleanup(context.__exit__, None, None, None)


class RepositoryTestCase(unittest.TestCase):
    """A test with a temporary directory at self.root that the server settings point at."""

    def make_root(self, policy=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        use_settings(self, self.root, policy)

    def make_repository(self, policy=None):
        self.make_root(policy)
        self.git("init", "-q", "-b", "main")

    def use_policy(self, policy):
        use_settings(self, self.root, policy)

    def git(self, *args, env=GIT_ENV):
        return subprocess.run(
            ["git", "-C", str(self.root), "-c", "core.hooksPath=/dev/null", *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()

    def write(self, path, data):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            target.write_bytes(data)
        else:
            target.write_text(data)

    def commit(self, message, stage=True):
        if stage:
            self.git("add", "--all")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

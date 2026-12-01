"""A synthetic Git repository with staged, unstaged and untracked changes."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def seed_workspace(workspace: Path) -> None:
    """Create only synthetic data, with three different Git change states."""
    workspace.mkdir(mode=0o755)
    (workspace / "src").mkdir(mode=0o755)
    source = workspace / "src" / "app.py"
    source.write_text('def greeting():\n    return "hello"\n', encoding="utf-8")
    readme = workspace / "README.md"
    readme.write_text("# Synthetic Project Explorer demo\n", encoding="utf-8")

    git_env = dict(
        os.environ,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Project Explorer Demo",
        GIT_AUTHOR_EMAIL="demo@example.invalid",
        GIT_COMMITTER_NAME="Project Explorer Demo",
        GIT_COMMITTER_EMAIL="demo@example.invalid",
    )
    # Do not let an inherited Git environment redirect writes to another repo.
    for key in tuple(git_env):
        if key.startswith("GIT_") and key not in {
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
        }:
            del git_env[key]

    def git(*arguments: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.attributesFile=/dev/null",
                *arguments,
            ],
            env=git_env,
            check=True,
            capture_output=True,
            timeout=10,
        )

    git("init", "--quiet", "--template=", "--initial-branch=main")
    git("add", "README.md", "src/app.py")
    git("commit", "--quiet", "-m", "Synthetic demo baseline")
    readme.write_text(readme.read_text() + "\nStaged documentation change.\n", encoding="utf-8")
    git("add", "README.md")
    source.write_text(
        'def greeting():\n    return "hello demo_needle"\n',
        encoding="utf-8",
    )
    (workspace / "notes.txt").write_text("Untracked demo notes.\n", encoding="utf-8")
    (workspace / ".env").write_text("SYNTHETIC_ONLY=not-a-real-secret\n", encoding="utf-8")
    for path in workspace.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)

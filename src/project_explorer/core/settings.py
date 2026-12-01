"""What this server reads: one repository, its policy and its worktree mounts.

All three come from the environment. They are read on first use, never at
import, so the host can import the tool surface and the access rules without a
repository. The server loads them before it accepts a call, so a bad value
stops it from starting; a value that fails to load is not cached, so it fails
again on every call instead of being skipped.

    PROJECT_ROOT              the repository's main working tree (required)
    PROJECT_POLICY_FILE       the project policy; unset applies the global rules only
    PROJECT_WORKTREE_MOUNTS   JSON [[host directory, path here], ...] for linked worktrees
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from .policy import ProjectPolicy

WORKTREE_MOUNT_PREFIX = Path("/worktrees")
MAX_WORKTREE_MOUNTS = 64

_UNSET: Any = object()
_root: Any = _UNSET
_policy: Any = _UNSET
_worktree_mounts: Any = _UNSET


def root_from_environment() -> Path:
    value = os.environ.get("PROJECT_ROOT")
    if not value:
        raise RuntimeError("PROJECT_ROOT is not set")
    root = Path(value).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("PROJECT_ROOT must be a directory")
    return root


def policy_from_environment() -> ProjectPolicy | None:
    path = os.environ.get("PROJECT_POLICY_FILE")
    return ProjectPolicy.load(Path(path)) if path else None


def worktree_mounts_from_environment() -> tuple[tuple[PurePosixPath, Path], ...]:
    raw = os.environ.get("PROJECT_WORKTREE_MOUNTS")
    if not raw:
        return ()
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) > MAX_WORKTREE_MOUNTS:
        raise ValueError("Invalid PROJECT_WORKTREE_MOUNTS")
    mounts = []
    for item in value:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not all(isinstance(part, str) and part.startswith("/") for part in item)
        ):
            raise ValueError("Invalid PROJECT_WORKTREE_MOUNTS")
        host, here = PurePosixPath(item[0]), Path(item[1])
        if ".." in host.parts or here.parent != WORKTREE_MOUNT_PREFIX:
            raise ValueError("Invalid PROJECT_WORKTREE_MOUNTS")
        mounts.append((host, here))
    return tuple(mounts)


def root() -> Path:
    """The repository's main working tree."""
    global _root
    if _root is _UNSET:
        _root = root_from_environment()
    return _root


def policy() -> ProjectPolicy | None:
    """The project policy, or None when only the global rules apply."""
    global _policy
    if _policy is _UNSET:
        _policy = policy_from_environment()
    return _policy


def worktree_mounts() -> tuple[tuple[PurePosixPath, Path], ...]:
    """(host directory, path here) for each directory mounted to make linked worktrees readable."""
    global _worktree_mounts
    if _worktree_mounts is _UNSET:
        _worktree_mounts = worktree_mounts_from_environment()
    return _worktree_mounts


def load() -> None:
    """Read everything now, so a bad value stops the server before it accepts a call."""
    root()
    policy()
    worktree_mounts()


@contextmanager
def override(*, root=_UNSET, policy=_UNSET, worktree_mounts=_UNSET):
    """Use the given values for the calls inside, then restore the previous ones; for tests."""
    global _root, _policy, _worktree_mounts
    previous = _root, _policy, _worktree_mounts
    if root is not _UNSET:
        _root = root
    if policy is not _UNSET:
        _policy = policy
    if worktree_mounts is not _UNSET:
        _worktree_mounts = worktree_mounts
    try:
        yield
    finally:
        _root, _policy, _worktree_mounts = previous

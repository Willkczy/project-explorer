"""Uncommitted files in the project's linked worktrees, read-only.

A linked worktree keeps its HEAD and index in .git/worktrees/<id> of the main
repository, which is already mounted, and its files elsewhere. serve mounts
the directories holding those files read-only and names each mount in
PROJECT_WORKTREE_MOUNTS as [host directory, path here]. A worktree is found
through .git/worktrees/<id>/gitdir, which records its host path, and is
readable only when its checked-out branch matches allowed_refs.

The worktree's own .git file is checked but never followed: the gitdir it
names is a host path. Git is pointed at .git/worktrees/<id> directly instead.
"""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import paths, settings
from .paths import Worktree
from .policy import is_branch_name

MAX_WORKTREES = 64
MAX_LINK_BYTES = 4096


def _policy():
    policy = settings.policy()
    if policy is None or not policy.allow_worktrees:
        raise PermissionError("This project's policy does not share worktrees")
    return policy


def _read_link(path: Path) -> str:
    """A small Git link file (HEAD, gitdir, commondir, .git), without following symlinks."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Not a regular file")
        data = stream.read(MAX_LINK_BYTES + 1)
    if len(data) > MAX_LINK_BYTES:
        raise ValueError("Link file too large")
    return data.decode("utf-8").strip()


def _local_path(host_directory: PurePosixPath) -> Path | None:
    """Where a worktree's host directory is mounted here, if it is."""
    for host, here in settings.worktree_mounts():
        if host_directory == host:
            return here
        if host_directory.parent == host:
            return here / host_directory.name
    return None


def _is_worktree_directory(directory: Path, worktree_id: str) -> bool:
    """The directory is a real one whose .git file points back at .git/worktrees/<worktree_id>."""
    try:
        if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory:
            return False
        link = _read_link(directory / ".git")
    except (OSError, ValueError):
        return False
    if not link.startswith("gitdir: "):
        return False
    target = PurePosixPath(link.removeprefix("gitdir: "))
    return target.name == worktree_id and target.parent.name == "worktrees" and target.parent.parent.name == ".git"


def _linked_worktrees() -> list[tuple[str, Worktree]]:
    """(id, worktree) for each mounted linked worktree on a branch, before the policy check."""
    base = settings.root() / ".git" / "worktrees"
    if base.is_symlink() or not base.is_dir():
        return []
    found = []
    with os.scandir(base) as entries:
        names = sorted(
            entry.name for entry in entries if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
        )
    for worktree_id in names[:MAX_WORKTREES]:
        git_dir = base / worktree_id
        try:
            # commondir ../.. ties the HEAD and index here to this repository's objects and refs.
            if _read_link(git_dir / "commondir") != "../..":
                continue
            head = _read_link(git_dir / "HEAD")
            gitdir = PurePosixPath(_read_link(git_dir / "gitdir"))
        except (OSError, ValueError):
            continue
        branch = head.removeprefix("ref: refs/heads/")
        if branch == head or not is_branch_name(branch):
            continue  # detached HEAD, or a name we do not accept
        if not gitdir.is_absolute() or gitdir.name != ".git" or ".." in gitdir.parts:
            continue
        root = _local_path(gitdir.parent)
        if root is not None and _is_worktree_directory(root, worktree_id):
            found.append((worktree_id, Worktree(branch, root, git_dir)))
    return found


def allowed_worktrees() -> list[Worktree]:
    """Readable linked worktrees: mounted, verified, and on a branch allowed_refs matches."""
    policy = _policy()
    return [worktree for _, worktree in _linked_worktrees() if policy.allows_ref(worktree.branch)]


def worktree_for(branch) -> Worktree:
    policy = _policy()
    if not is_branch_name(branch) or not policy.allows_ref(branch):
        raise PermissionError(
            "Worktree not allowed; pass the branch of a worktree that list_git_refs lists with worktree"
        )
    for worktree in allowed_worktrees():
        if worktree.branch == branch:
            return worktree
    raise ValueError(
        "No readable worktree has this branch checked out; list_git_refs shows which branches have one. "
        "Omit worktree to read the checked-out branch, or pass the branch as ref to read its commits"
    )


@contextmanager
def selected(branch: str | None):
    """Read the worktree that has branch checked out for the calls inside; None reads the main tree."""
    if branch is None:
        yield None
        return
    with paths.reading_worktree(worktree_for(branch)) as worktree:
        yield worktree

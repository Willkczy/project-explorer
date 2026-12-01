from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from . import settings
from .access import is_allowed_file, is_excluded_directory


@dataclass(frozen=True)
class Worktree:
    """A linked worktree one tool call reads instead of the main working tree."""

    branch: str
    root: Path  # its files
    git_dir: Path  # its HEAD and index: .git/worktrees/<id> in the main repository


_ACTIVE_WORKTREE: ContextVar[Worktree | None] = ContextVar("active_worktree", default=None)


def active_worktree() -> Worktree | None:
    return _ACTIVE_WORKTREE.get()


def project_root() -> Path:
    """The working tree the current call reads: the selected worktree, else the main one."""
    worktree = _ACTIVE_WORKTREE.get()
    return settings.root() if worktree is None else worktree.root


@contextmanager
def reading_worktree(worktree: Worktree):
    """Point path resolution, file reads and Git at worktree for the calls inside."""
    token = _ACTIVE_WORKTREE.set(worktree)
    try:
        yield worktree
    finally:
        _ACTIVE_WORKTREE.reset(token)


def _resolve_inside_root(relative_path: str) -> tuple[Path, str]:
    """Resolve a path inside the working tree without symlinks; no policy check yet."""

    if (
        not isinstance(relative_path, str)
        or not relative_path
        or len(relative_path) > 512
        or "\\" in relative_path
        or "\x00" in relative_path
    ):
        raise ValueError("Invalid path")

    path = Path(relative_path)

    if path.is_absolute() or ".." in path.parts:
        raise PermissionError("Path traversal denied")

    root = project_root()
    current = root

    # Reject symlinks in every path component.
    for part in path.parts:
        current = current / part

        if current.is_symlink():
            raise PermissionError("Symlink denied")

    resolved = current.resolve(strict=True)

    # Ensure resolved path stays inside the working tree.
    if not resolved.is_relative_to(root):
        raise PermissionError("Outside project root")

    relative = resolved.relative_to(root).as_posix()

    return resolved, relative


def resolve_project_path(relative_path: str) -> Path:
    """Resolve and authorize a path inside the working tree."""

    resolved, relative = _resolve_inside_root(relative_path)

    # Root itself is always allowed.
    if resolved == project_root():
        return resolved

    # Apply centralized access policy.
    if resolved.is_dir():
        if is_excluded_directory(relative):
            raise PermissionError("Directory excluded")

    elif resolved.is_file():
        if not is_allowed_file(relative):
            raise PermissionError("File not allowed")

    else:
        raise PermissionError("Unsupported file type")

    return resolved


def resolve_listing_directory(relative_path: str, is_listed=None) -> Path:
    """Resolve a directory whose entries may be listed.

    An authorized directory resolves as with resolve_project_path. With
    is_listed(path, kind), from show_all_names, a directory listed by name only
    also resolves; it is only ever scanned for names, never read from.
    """

    try:
        return resolve_project_path(relative_path)
    except PermissionError:
        if is_listed is None:
            raise

    resolved, relative = _resolve_inside_root(relative_path)

    if not resolved.is_dir() or not is_listed(relative, "directory"):
        raise PermissionError("Directory excluded")

    return resolved

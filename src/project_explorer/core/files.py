import os
from collections import deque
from pathlib import Path, PurePosixPath

from . import access
from .git import _run_git
from .paths import resolve_listing_directory, resolve_project_path
from .read import read_project_file_bytes

MAX_SCANNED_ENTRIES = 500
MAX_SEARCH_FILES = 100
MAX_SEARCH_FILE_BYTES = 64 * 1024

MAX_TREE_DEPTH = 3
MAX_TREE_ENTRIES = 100
MAX_TREE_SCANNED = 500


def check_tree_depth(max_depth) -> None:
    if not 1 <= max_depth <= MAX_TREE_DEPTH:
        raise ValueError("max_depth must be between 1 and 3")


NAMES_UNAVAILABLE = (
    "Names of files outside the shared set are not listed: Git's file list "
    "could not be read within the size and time limits."
)


class NameSet:
    """Paths Git knows, for show_all_names: which names may be listed although unreadable."""

    def __init__(self, paths):
        self.files = frozenset(paths)
        self.directories = frozenset(
            parent.as_posix()
            for path in self.files
            for parent in PurePosixPath(path).parents
            if parent.as_posix() != "."
        )

    def lists(self, path: str, kind: str) -> bool:
        known = self.directories if kind == "directory" else self.files
        return path in known and access.is_listed_name(path, kind)


def working_tree_names() -> tuple[NameSet | None, str | None]:
    """Tracked files plus untracked ones .gitignore does not ignore, when the policy shows all names.

    Returns (names, None), (None, None) when names are not shown, or
    (None, note) when Git's list could not be read.
    """
    if not access.shows_all_names():
        return None, None
    try:
        raw = _run_git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    except (RuntimeError, ValueError):
        return None, NAMES_UNAVAILABLE
    return NameSet(os.fsdecode(path) for path in raw.split(b"\0") if path), None


def walk_tree(root, max_depth: int, scan, is_visible, is_listed=None) -> tuple[list[dict], bool]:
    """Breadth-first tree entries, shared by the working tree and committed refs.

    scan(directory, budget) returns one directory's (name, kind) children, how
    many raw entries it read, and whether it stopped at budget. is_visible(path,
    kind) applies the access policy. Directories come first, then names ignoring case.

    With is_listed(path, kind), from show_all_names, entries is_visible rejects
    are listed by name too, and every file entry carries readable.
    """

    entries = []
    scanned = 0
    truncated = False

    queue = deque([(root, 0)])

    while queue and not truncated:
        relative_dir, depth = queue.popleft()
        children, used, truncated = scan(relative_dir, MAX_TREE_SCANNED - scanned)
        scanned += used

        children.sort(key=lambda x: (x[1] != "directory", x[0].lower()))

        for name, kind in children:
            if len(entries) >= MAX_TREE_ENTRIES:
                truncated = True
                break

            relative_child = relative_dir / name
            child = relative_child.as_posix()

            if is_visible(child, kind):
                readable = True
            elif is_listed is not None and is_listed(child, kind):
                readable = False
            else:
                continue

            entry = {
                "path": child,
                "type": kind,
                "depth": depth + 1,
            }
            if is_listed is not None and kind == "file":
                entry["readable"] = readable
            entries.append(entry)

            if kind == "directory" and depth + 1 < max_depth:
                queue.append((relative_child, depth + 1))

    return entries, truncated


def _scan_directory(relative_dir: Path, budget: int, is_listed=None):
    directory = resolve_listing_directory(relative_dir.as_posix(), is_listed)
    children = []
    used = 0

    with os.scandir(directory) as iterator:
        for item in iterator:
            if used >= budget:
                return children, used, True

            used += 1

            if item.is_symlink():
                continue

            if item.is_dir(follow_symlinks=False):
                kind = "directory"
            elif item.is_file(follow_symlinks=False):
                kind = "file"
            else:
                continue

            children.append((item.name, kind))

    return children, used, False


def _resolves(relative_path: str, _kind: str) -> bool:
    try:
        resolve_project_path(relative_path)
    except (ValueError, PermissionError, OSError):
        return False
    return True


def _with_names_note(result: dict, note: str | None) -> dict:
    return {**result, "names_note": note} if note else result


def get_project_tree_data(path: str = ".", max_depth: int = 2) -> dict:
    """The working-tree directory tree under one authorized directory.

    Under show_all_names, the directory may also be one listed by name only,
    and each file entry says whether it is readable.
    """

    check_tree_depth(max_depth)

    names, note = working_tree_names()
    is_listed = names.lists if names is not None else None
    root = resolve_listing_directory(path, is_listed)

    if not root.is_dir():
        raise ValueError("Path is not a directory")

    entries, truncated = walk_tree(
        Path(path),
        max_depth,
        lambda directory, budget: _scan_directory(directory, budget, is_listed),
        _resolves,
        is_listed,
    )

    return _with_names_note(
        {
            "path": path,
            "max_depth": max_depth,
            "entries": entries,
            "truncated": truncated,
        },
        note,
    )


LIST_SCAN_LIMIT = 500
LIST_RESULT_LIMIT = 50


def list_directory_data(path: str = ".") -> dict:
    """One directory's entries; under show_all_names, files carry readable."""

    names, note = working_tree_names()
    is_listed = names.lists if names is not None else None
    directory = resolve_listing_directory(path, is_listed)

    if not directory.is_dir():
        raise ValueError("Path is not a directory")

    items = []
    scan_truncated = False

    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= LIST_SCAN_LIMIT:
                scan_truncated = True
                break

            if entry.is_symlink():
                continue

            relative_path = (Path(path) / entry.name).as_posix()
            readable = True

            try:
                safe_path = resolve_project_path(relative_path)
            except (ValueError, PermissionError, OSError):
                if entry.is_dir(follow_symlinks=False):
                    kind = "directory"
                elif entry.is_file(follow_symlinks=False):
                    kind = "file"
                else:
                    continue
                listed_path = PurePosixPath(relative_path).as_posix()
                if is_listed is None or not is_listed(listed_path, kind):
                    continue
                readable = False
            else:
                if safe_path.is_dir():
                    kind = "directory"
                elif safe_path.is_file():
                    kind = "file"
                else:
                    continue

            item = {
                "name": entry.name,
                "type": kind,
                "path": relative_path,
            }
            if is_listed is not None and kind == "file":
                item["readable"] = readable
            items.append(item)

    items.sort(
        key=lambda item: (
            item["type"] != "directory",
            item["name"].lower(),
        )
    )

    return _with_names_note(
        {
            "path": path,
            "entries": items[:LIST_RESULT_LIMIT],
            "truncated": scan_truncated or len(items) > LIST_RESULT_LIMIT,
        },
        note,
    )


def collect_searchable_files(path: str = ".") -> dict:
    """Capture bounded, authorized file contents under one directory.

    Search consumes these bytes, never the mutable workspace paths again.
    """

    pending = deque([Path(path)])
    files = []
    contents = {}
    scanned = 0
    truncated = False

    while pending and not truncated:
        relative_dir = pending.popleft()

        try:
            directory = resolve_project_path(relative_dir.as_posix())

            with os.scandir(directory) as entries:
                for entry in entries:
                    if scanned >= MAX_SCANNED_ENTRIES:
                        truncated = True
                        break

                    scanned += 1

                    if entry.is_symlink():
                        continue

                    relative_path = (relative_dir / entry.name).as_posix()

                    try:
                        resolve_project_path(relative_path)

                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(relative_path))

                        elif entry.is_file(follow_symlinks=False):
                            if len(files) >= MAX_SEARCH_FILES:
                                truncated = True
                                break

                            files.append(relative_path)
                            identity = entry.stat(follow_symlinks=False)
                            try:
                                contents[relative_path] = read_project_file_bytes(
                                    relative_path,
                                    MAX_SEARCH_FILE_BYTES,
                                    expected_identity=(identity.st_dev, identity.st_ino),
                                )
                            except ValueError:
                                # Like rg --max-filesize 64K, skip oversized files.
                                continue
                            except OSError:
                                # A changed, removed, or denied candidate was not searched.
                                truncated = True

                    except (
                        ValueError,
                        PermissionError,
                        OSError,
                    ):
                        continue

        except (ValueError, PermissionError, OSError):
            continue

    return {
        "files": sorted(files),
        "contents": contents,
        "entries_scanned": scanned,
        "truncated": truncated,
    }

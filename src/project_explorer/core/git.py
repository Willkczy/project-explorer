from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from pathlib import PurePosixPath

from . import settings
from .access import is_allowed_file, is_listed_name
from .paths import active_worktree, project_root, resolve_project_path
from .read import refuse_secret

MAX_CAPTURE_BYTES = 256_000
MAX_STDERR_BYTES = 32_768
MAX_STATUS_ENTRIES = 100
MAX_DIFF_CHARS = 12_000
GIT_TIMEOUT_SECONDS = 5


def _run_git(arguments: list[str]) -> bytes:
    """Run Git with bounded output and execution time.

    In a selected worktree, Git is pointed at its .git/worktrees/<id> directly:
    the worktree's own .git file names a host path that does not exist here.
    """

    root = project_root()
    worktree = active_worktree()
    git_directory = root / ".git" if worktree is None else worktree.git_dir

    if git_directory.is_symlink() or not git_directory.is_dir():
        raise ValueError("A regular .git directory is required")

    location = ["-C", str(root)]
    if worktree is not None:
        location += ["--git-dir", str(git_directory), "--work-tree", str(root)]

    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_PAGER": "cat",
    }

    command = [
        "/usr/bin/git",
        *location,
        "-c",
        f"safe.directory={root}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        *arguments,
    ]

    process = subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
    chunks = []
    stdout_size = 0
    stderr_size = 0
    success = False

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")

            while selector.get_map():
                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    raise RuntimeError("Git operation timed out")

                ready = selector.select(remaining)

                if not ready:
                    raise RuntimeError("Git operation timed out")

                for key, _ in ready:
                    chunk = os.read(key.fileobj.fileno(), 8192)

                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue

                    if key.data == "stdout":
                        stdout_size += len(chunk)

                        if stdout_size > MAX_CAPTURE_BYTES:
                            raise ValueError("Git output exceeds size limit")

                        chunks.append(chunk)
                    else:
                        stderr_size += len(chunk)

                        if stderr_size > MAX_STDERR_BYTES:
                            raise ValueError("Git error output exceeds size limit")

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise RuntimeError("Git operation timed out")

        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Git operation timed out") from exc

        if returncode != 0:
            raise RuntimeError("Git operation failed")

        success = True
        return b"".join(chunks)

    finally:
        try:
            if not success:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

                if process.poll() is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if process.poll() is None:
                    process.kill()
                process.wait()
        finally:
            process.stdout.close()
            process.stderr.close()


def _is_allowed_deleted_path(relative_path: str) -> bool:
    """Authorize a missing path reported as deleted by Git."""

    if not relative_path or len(relative_path) > 512 or "\\" in relative_path or "\x00" in relative_path:
        return False

    path = PurePosixPath(relative_path)

    if path.is_absolute() or ".." in path.parts or path.as_posix() != relative_path:
        return False

    if not is_allowed_file(relative_path):
        return False

    current = project_root()

    for part in path.parts:
        current = current / part
        if current.is_symlink():
            return False

    # Only missing files use this special authorization.
    return not current.exists()


UNREADABLE_NOTE = (
    "Files in unreadable are listed by name only: the project policy does not "
    "share their content, so their diffs and text cannot be read. Tell the user "
    "which changed files you could not read."
)


def _status_entry(relative_path: str, code: str) -> dict:
    return {
        "path": relative_path,
        "status": code,
        "staged": code[0] not in (" ", "?"),
        "unstaged": code[1] not in (" ", "?"),
        "untracked": code == "??",
    }


def get_git_status_data() -> dict:
    """Return authorized staged, unstaged, and untracked files.

    Under show_all_names, changed files the policy does not share are
    returned by name in unreadable.
    """

    policy = settings.policy()
    names = policy is not None and policy.show_all_names
    arguments = [
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=all",
    ]
    if policy is not None:
        pathspecs = policy.name_pathspecs() if names else policy.git_status_pathspecs()
        arguments.extend(["--", *pathspecs])
    raw = _run_git(arguments)

    entries = []
    unreadable = []
    filtered_count = 0
    truncated = False

    for record in raw.split(b"\x00"):
        if not record:
            continue

        if len(record) < 4 or record[2:3] != b" ":
            raise RuntimeError("Invalid Git status response")

        code = record[:2].decode("ascii")
        relative_path = os.fsdecode(record[3:])

        try:
            safe_path = resolve_project_path(relative_path)
            allowed = safe_path.is_file()
        except FileNotFoundError:
            allowed = "D" in code and _is_allowed_deleted_path(relative_path)
        except (PermissionError, ValueError, OSError):
            allowed = False

        if not allowed:
            if names and _is_listed_change(relative_path):
                if len(unreadable) >= MAX_STATUS_ENTRIES:
                    truncated = True
                    break
                unreadable.append(_status_entry(relative_path, code))
            else:
                filtered_count += 1
            continue

        if len(entries) >= MAX_STATUS_ENTRIES:
            truncated = True
            break

        entries.append(_status_entry(relative_path, code))

    result = {
        "entries": entries,
        "filtered_count": filtered_count,
        "truncated": truncated,
        "limitations": ("Deleted paths are listed, but diff requires an existing file"),
    }
    if names:
        result["unreadable"] = unreadable
        if unreadable:
            result["unreadable_note"] = UNREADABLE_NOTE
    return result


def _is_listed_change(relative_path: str) -> bool:
    """A changed path show_all_names may name: no symlink on the way, not a directory."""

    if not is_listed_name(relative_path, "file"):
        return False

    current = project_root()

    for part in PurePosixPath(relative_path).parts:
        current = current / part
        if current.is_symlink():
            return False

    return not current.is_dir()


def get_git_diff_data(
    path: str,
    staged: bool = False,
) -> dict:
    """Return the authorized Git diff for one existing file."""

    if not isinstance(staged, bool):
        raise ValueError("staged must be a boolean")

    safe_path = resolve_project_path(path)

    if not safe_path.is_file():
        raise ValueError("Path must be an existing file")

    relative_path = safe_path.relative_to(project_root()).as_posix()

    arguments = [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--unified=3",
    ]

    if staged:
        arguments.append("--cached")

    arguments.extend(
        [
            "--",
            f":(literal){relative_path}",
        ]
    )

    output = _run_git(arguments).decode(
        "utf-8",
        errors="replace",
    )
    if active_worktree() is not None:
        refuse_secret(output, "Diff", "diff line")

    return {
        "path": relative_path,
        "staged": staged,
        "diff": output[:MAX_DIFF_CHARS],
        "truncated": len(output) > MAX_DIFF_CHARS,
    }

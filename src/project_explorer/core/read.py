import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import paths
from .access import is_allowed_file, is_excluded_directory
from .paths import resolve_project_path
from .secret_scan import find_secret

MAX_FILE_BYTES = 256_000
MAX_LINES = 400
MAX_OUTPUT_CHARS = 40_000
MAX_LINE_CHARS = 2_000


def _validate_relative_read_path(relative_path: str) -> None:
    """Reject invalid or policy-disallowed paths before opening."""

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

    if not path.parts:
        raise ValueError("Path is not a file")

    for index in range(1, len(path.parts)):
        directory = Path(*path.parts[:index]).as_posix()
        if is_excluded_directory(directory):
            raise PermissionError("Directory excluded")

    if not is_allowed_file(path.as_posix()):
        raise PermissionError("File not allowed")


@contextmanager
def _open_regular_file_no_follow(relative_path: str):
    """Read a regular file through directory file descriptors."""

    parts = Path(relative_path).parts

    if not parts:
        raise ValueError("Path is not a file")

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

    with ExitStack() as stack:
        directory_fd = os.open(
            paths.project_root(),
            directory_flags,
        )
        stack.callback(os.close, directory_fd)

        for part in parts[:-1]:
            directory_fd = os.open(
                part,
                directory_flags,
                dir_fd=directory_fd,
            )
            stack.callback(os.close, directory_fd)

        file_fd = os.open(
            parts[-1],
            file_flags,
            dir_fd=directory_fd,
        )
        stack.callback(os.close, file_fd)

        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise PermissionError("Not a regular file")

        with os.fdopen(
            file_fd,
            "rb",
            closefd=False,
        ) as opened_file:
            yield opened_file


def read_project_file_bytes(
    path: str,
    max_bytes: int = MAX_FILE_BYTES,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> bytes:
    """Capture bounded bytes using the same FD and identity checks as reads.

    This detects the tested path replacements; it is not an atomic snapshot
    against a host that can modify the filesystem or an already opened file.
    """
    _validate_relative_read_path(path)

    # Open first, then validate while retaining the same FD.
    with _open_regular_file_no_follow(path) as opened_file:
        checked_path = resolve_project_path(path)

        # Detect a changed file identity.
        opened_stat = os.fstat(opened_file.fileno())
        current_stat = os.stat(
            checked_path,
            follow_symlinks=False,
        )

        if (
            opened_stat.st_dev != current_stat.st_dev
            or opened_stat.st_ino != current_stat.st_ino
            or (expected_identity is not None and expected_identity != (opened_stat.st_dev, opened_stat.st_ino))
        ):
            raise PermissionError("File changed during validation")

        data = opened_file.read(max_bytes + 1)

    if len(data) > max_bytes:
        raise ValueError("File exceeds size limit")

    return data


def validate_line_range(start_line: int, end_line: int | None) -> int:
    """Reject ranges outside 1..N or wider than one call allows.

    Returns the end line; None means the widest range one call allows.
    The renderer stops at the end of the file.
    """

    if end_line is None and type(start_line) is int and start_line >= 1:
        return start_line + MAX_LINES - 1

    if (
        type(start_line) is not int
        or type(end_line) is not int
        or start_line < 1
        or end_line < start_line
        or end_line - start_line + 1 > MAX_LINES
    ):
        raise ValueError("Invalid line range")

    return end_line


def render_line_range(
    path: str,
    data: bytes,
    start_line: int,
    end_line: int,
) -> dict:
    """Decode UTF-8 bytes and build the bounded, numbered read result."""

    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise ValueError("File is not valid UTF-8") from None

    total_lines = len(lines)

    if start_line > total_lines:
        raise ValueError("Start line exceeds file length")

    selected = []
    chars_used = 0
    actual_end = start_line - 1
    truncated = False

    for line_number in range(
        start_line,
        min(end_line, total_lines) + 1,
    ):
        original = lines[line_number - 1]

        rendered = f"{line_number}: {original[:MAX_LINE_CHARS]}"

        if len(original) > MAX_LINE_CHARS:
            rendered += " [line truncated]"
            truncated = True

        needed = len(rendered) + (1 if selected else 0)

        if chars_used + needed > MAX_OUTPUT_CHARS:
            truncated = True
            break

        selected.append(rendered)
        chars_used += needed
        actual_end = line_number

    return {
        "path": Path(path).as_posix(),
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "content": "\n".join(selected),
        "has_more": actual_end < total_lines,
        "truncated": truncated,
    }


def read_project_file_content(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> dict:
    """Read a bounded range of lines from an authorized file."""

    end_line = validate_line_range(start_line, end_line)
    data = read_project_file_bytes(path)
    if paths.active_worktree() is not None:
        refuse_secret(data.decode("utf-8", errors="replace"), "File", "line")
    return render_line_range(path, data, start_line, end_line)


def refuse_secret(text: str, what: str, unit: str) -> None:
    """Refuse text with a secret-like value.

    The main working tree is scanned once before serve starts; worktrees and
    committed versions change after that, so their text is scanned on every read.
    """
    found = find_secret(text)
    if found:
        raise PermissionError(f"{what} contains a secret-like value ({found[0]}, {unit} {found[1]}); not returned")

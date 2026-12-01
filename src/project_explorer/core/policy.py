"""An optional, fail-closed source export policy for one repository."""

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath


def _paths(values, label):
    if not isinstance(values, list) or len(values) > 256:
        raise ValueError(f"Invalid {label}")
    for value in values:
        if not isinstance(value, str) or not value or len(value) > 512:
            raise ValueError(f"Invalid {label}")
        parsed = PurePosixPath(value)
        if (
            parsed.is_absolute()
            or not parsed.parts
            or ".." in parsed.parts
            or parsed.as_posix() != value
            or any(c in value for c in "\\\x00*?[]")
        ):
            raise ValueError(f"Invalid {label}")
    return tuple(values)


MAX_REF_PATTERNS = 32
MAX_REF_CHARS = 200


def is_branch_name(name, *, pattern=False):
    """Accept a conservative subset of Git branch names (refs/heads/ is implied)."""
    allowed = r"[A-Za-z0-9._/*-]+" if pattern else r"[A-Za-z0-9._/-]+"
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_REF_CHARS or not re.fullmatch(allowed, name):
        return False
    if name == "HEAD" or name.startswith(("-", "refs/")) or ".." in name:
        return False
    return all(part and not part.startswith(".") and not part.endswith((".", ".lock")) for part in name.split("/"))


def _ref_patterns(values):
    if not isinstance(values, list) or len(values) > MAX_REF_PATTERNS:
        raise ValueError("Invalid allowed refs")
    if not all(is_branch_name(value, pattern=True) for value in values):
        raise ValueError("Invalid allowed refs")
    return tuple(values)


def _ref_regex(pattern):
    # "*" matches within one path segment only, so "agent/*" never reaches "agent/a/b".
    return re.compile("[^/]*".join(re.escape(part) for part in pattern.split("*")))


@dataclass(frozen=True)
class ProjectPolicy:
    name: str
    directories: tuple[str, ...]
    files: tuple[str, ...]
    extensions: tuple[str, ...]
    excluded_directories: tuple[str, ...]
    refs: tuple[str, ...] = ()
    # List the names of files outside the shared set, marked unreadable; their content stays closed.
    show_all_names: bool = False
    # Read the uncommitted files of linked worktrees whose branch matches allowed_refs.
    allow_worktrees: bool = False

    @classmethod
    def from_dict(cls, value):
        keys = {"version", "name", "allowed_directories", "allowed_files", "allowed_extensions", "excluded_directories"}
        if (
            not isinstance(value, dict)
            or set(value) - {"allowed_refs", "show_all_names", "allow_worktrees"} != keys
            or type(value["version"]) is not int
            or value["version"] != 1
        ):
            raise ValueError("Invalid project policy schema")
        show_all_names = value.get("show_all_names", False)
        if type(show_all_names) is not bool:
            raise ValueError("show_all_names must be true or false")
        allow_worktrees = value.get("allow_worktrees", False)
        if type(allow_worktrees) is not bool:
            raise ValueError("allow_worktrees must be true or false")
        if not isinstance(value["name"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value["name"]):
            raise ValueError("Invalid project policy name")
        directories = _paths(value["allowed_directories"], "allowed directories")
        files = _paths(value["allowed_files"], "allowed files")
        if not directories and not files:
            raise ValueError("At least one allowed directory or file is required")
        extensions = value["allowed_extensions"]
        if (
            not isinstance(extensions, list)
            or not extensions
            or not all(isinstance(item, str) and re.fullmatch(r"\.[a-z0-9]{1,12}", item) for item in extensions)
        ):
            raise ValueError("Invalid source extensions")
        excluded = _paths(value["excluded_directories"], "excluded directories")
        if any("/" in item for item in excluded):
            raise ValueError("Excluded directories must be basenames")
        refs = _ref_patterns(value.get("allowed_refs", []))
        if allow_worktrees and not refs:
            raise ValueError("allow_worktrees needs allowed_refs: a worktree is chosen by its branch")
        return cls(
            value["name"],
            directories,
            files,
            tuple(extensions),
            tuple(item.lower() for item in excluded),
            refs,
            show_all_names,
            allow_worktrees,
        )

    @classmethod
    def load(cls, path):
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Policy must be a regular file")
            raw = stream.read(64_001)
        if len(raw) > 64_000:
            raise ValueError("Policy exceeds size limit")
        return cls.from_dict(json.loads(raw))

    def allows_directory(self, path):
        if path == ".":
            return True
        if any(part.lower() in self.excluded_directories for part in PurePosixPath(path).parts):
            return False
        return any(
            path == root or path.startswith(root + "/") or root.startswith(path + "/") for root in self.directories
        ) or any(file.startswith(path + "/") for file in self.files)

    def allows_file(self, path):
        parent = PurePosixPath(path).parent.as_posix()
        if not self.allows_directory(parent):
            return False
        if path in self.files:
            return True
        return PurePosixPath(path).suffix.lower() in self.extensions and any(
            path.startswith(root + "/") for root in self.directories
        )

    def allows_ref(self, name):
        """Whether a local branch name matches allowed_refs; an empty list allows none."""
        return is_branch_name(name) and any(_ref_regex(pattern).fullmatch(name) for pattern in self.refs)

    def git_status_pathspecs(self):
        specs = [f":(literal){path}" for path in self.files]
        specs += [f":(glob){root}/**/*{extension}" for root in self.directories for extension in self.extensions]
        specs += [f":(exclude,glob)**/{name}/**" for name in self.excluded_directories]
        return specs

    def name_pathspecs(self):
        """The whole tree minus excluded_directories, for listing names under show_all_names."""
        return [".", *(f":(exclude,glob)**/{name}/**" for name in self.excluded_directories)]

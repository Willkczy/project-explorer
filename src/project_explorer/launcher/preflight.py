"""Checks on a repository and its policy before any of it is served."""

from __future__ import annotations

import configparser
import os
import stat
import tempfile
from pathlib import Path

from ..checks import require
from ..core.access import directory_excluded, file_allowed
from ..core.secret_scan import SECRET_PATTERNS


def regular_bytes(path, limit=256_000):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "Expected a regular file")
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"File exceeds preflight size limit: {path.name}")
    return data


def write_file(path, text, mode):
    require(not path.is_symlink(), "Refusing a symlink in project state")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(text)
            output.flush()
            temporary.chmod(mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def validate_root(path):
    root = Path(path).expanduser().resolve(strict=True)
    require(root.is_dir() and root != Path("/"), "A specific repository directory is required")
    git = root / ".git"
    require(git.is_dir() and not git.is_symlink(), "A regular .git directory is required")
    require(not (git / "commondir").exists(), "Shared Git directories are not supported")
    require(not (git / "objects" / "info" / "alternates").exists(), "External Git object stores are not supported")
    return root


def safe_git_config(root):
    """Copy only format/boolean settings; exclude filters, includes, remotes, hooks."""
    parser = configparser.ConfigParser(interpolation=None, strict=False, allow_no_value=True)
    try:
        parser.read_string(regular_bytes(root / ".git" / "config", 64_000).decode("utf-8"))
    except configparser.Error:
        raise ValueError("Unable to parse repository Git settings") from None
    object_format = parser.get("extensions", "objectformat", fallback="sha1").strip().strip('"')
    require(object_format in {"sha1", "sha256"}, "Unsupported Git object format")
    text = "[core]\n"
    text += f"\trepositoryformatversion = {1 if object_format == 'sha256' else 0}\n"
    text += "\tbare = false\n\tfsmonitor = false\n\thooksPath = /dev/null\n\tattributesFile = /dev/null\n"
    for key in ("filemode", "ignorecase", "precomposeunicode"):
        if parser.has_option("core", key):
            value = parser.get("core", key)
            value = "true" if value is None else value.strip().strip('"').lower()
            require(value in {"true", "false", "yes", "no", "on", "off", "1", "0"}, "Invalid Git boolean setting")
            text += f"\t{key} = {value}\n"
    if object_format == "sha256":
        text += "[extensions]\n\tobjectFormat = sha256\n"
    return text


def export_manifest(root, policy):
    """List and scan what the server would share under policy; never descend into excluded directories.

    The policy is asked first, so a name it does not share is skipped whatever characters
    it contains. The combined rule the server applies then decides the rest, and refuses
    the whole project when a shared name is one the tools could never address.
    """
    files = []
    findings = []
    for directory, names, entries in os.walk(root, followlinks=False):
        relative = Path(directory).relative_to(root)
        names[:] = sorted(
            name
            for name in names
            if not (Path(directory) / name).is_symlink()
            and policy.allows_directory((relative / name).as_posix())
            and not directory_excluded((relative / name).as_posix(), policy)
        )
        for name in sorted(entries):
            path = Path(directory) / name
            candidate = (relative / name).as_posix()
            if path.is_symlink() or not policy.allows_file(candidate) or not file_allowed(candidate, policy):
                continue
            require(len(files) < 5000, "Export manifest exceeds candidate limit")
            data = regular_bytes(path)
            files.append(candidate)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"Authorized source is not UTF-8: {candidate}") from None
            for kind, pattern in SECRET_PATTERNS.items():
                match = pattern.search(text)
                if match:
                    findings.append({"path": candidate, "line": text.count("\n", 0, match.start()) + 1, "kind": kind})
    return {"name": policy.name, "files": sorted(files), "secret_indicators": findings}

from pathlib import PurePosixPath

from . import settings
from .secret_scan import find_secret

# Supported source code and text files
ALLOWED_EXTENSIONS = set(
    """
.py .pyi .js .jsx .ts .tsx .mts .cts .mjs .cjs
.go .rs .java .kt .swift .rb .php
.c .h .cpp .hpp .vue .svelte
.md .mdx .rst .txt
.json .yaml .yml .toml .xml .ini .cfg
.html .css .scss .sql
.sh .bash .zsh .tf .proto .graphql
""".split()
)


# Important files without standard extensions
ALLOWED_FILENAMES = {
    "dockerfile",
    "makefile",
    "justfile",
    "gemfile",
    "license",
    ".gitignore",
    ".dockerignore",
    ".editorconfig",
}


# Directories excluded from exploration
EXCLUDED_DIRECTORIES = {
    ".git",
    ".ssh",
    ".aws",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".next",
    "dist",
    "build",
    "coverage",
    ".pytest_cache",
    ".mypy_cache",
}


# Sensitive filenames and formats
SENSITIVE_FILENAMES = {
    ".npmrc",
    ".pypirc",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
}

SENSITIVE_STEMS = {
    "secret",
    "secrets",
    "credential",
    "credentials",
    "password",
    "passwords",
    "token",
    "tokens",
    "private_key",
    "service_account",
    "service-account",
}

SENSITIVE_EXTENSIONS = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
}


def _get_parts(path: str) -> tuple[str, ...]:
    """Validate and split a project-relative path."""

    if not isinstance(path, str) or not path:
        raise ValueError("Invalid path")

    if "\\" in path or "\x00" in path:
        raise ValueError("Invalid path")

    parsed = PurePosixPath(path)

    if parsed.is_absolute() or ".." in parsed.parts:
        raise ValueError("Invalid relative path")

    return parsed.parts


def _globally_excluded(parts: tuple[str, ...]) -> bool:
    """Whether directory parts hit the global rules, before any project policy."""

    for index, part in enumerate(parts):
        name = part.lower()

        if name in EXCLUDED_DIRECTORIES:
            return True

        # Allow .github only at the repository root.
        if name.startswith("."):
            if not (index == 0 and name == ".github"):
                return True

    return False


def _is_sensitive_filename(filename: str) -> bool:
    """Whether a lowercased file name is closed by the global rules, content and name alike."""

    if filename.startswith(".env"):
        return True

    if filename in SENSITIVE_FILENAMES:
        return True

    if any(filename == stem or filename.startswith((f"{stem}.", f"{stem}_", f"{stem}-")) for stem in SENSITIVE_STEMS):
        return True

    if PurePosixPath(filename).suffix in SENSITIVE_EXTENSIONS:
        return True

    return filename.startswith(".") and filename not in ALLOWED_FILENAMES


# The rules for a given policy. None applies the global rules only.


def directory_excluded(path: str, policy) -> bool:
    """Whether the global rules or the policy close a directory."""

    parts = _get_parts(path)

    if _globally_excluded(parts):
        return True

    return policy is not None and not policy.allows_directory(path)


def file_allowed(path: str, policy) -> bool:
    """Whether a file's content may be read: the global rules first, then the policy."""

    parts = _get_parts(path)

    if not parts:
        return False

    if len(parts) > 1:
        parent = "/".join(parts[:-1])

        if directory_excluded(parent, policy):
            return False

    filename = parts[-1].lower()

    if _is_sensitive_filename(filename):
        return False

    allowed = filename in ALLOWED_FILENAMES or PurePosixPath(filename).suffix in ALLOWED_EXTENSIONS
    return allowed and (policy is None or policy.allows_file(path))


def name_listed(path: str, kind: str, policy) -> bool:
    """Whether show_all_names lists this path by name although its content is not shared.

    The global rules, excluded_directories, and secret-like names stay hidden
    by name too; only the allowed directories, files, and extensions are relaxed.
    Callers check that the path exists and that read access is refused.
    """

    if policy is None or not policy.show_all_names:
        return False

    try:
        parts = _get_parts(path)
    except ValueError:
        return False

    if not parts or PurePosixPath(path).as_posix() != path:
        return False

    directories = parts if kind == "directory" else parts[:-1]

    if _globally_excluded(directories):
        return False

    if any(part.lower() in policy.excluded_directories for part in directories):
        return False

    if kind != "directory" and _is_sensitive_filename(parts[-1].lower()):
        return False

    return find_secret(path) is None


# The same rules under the policy this server runs with.


def is_excluded_directory(path: str) -> bool:
    return directory_excluded(path, settings.policy())


def is_allowed_file(path: str) -> bool:
    return file_allowed(path, settings.policy())


def shows_all_names() -> bool:
    """Whether this server lists files outside the shared set by name."""
    policy = settings.policy()
    return policy is not None and policy.show_all_names


def is_listed_name(path: str, kind: str) -> bool:
    return name_listed(path, kind, settings.policy())

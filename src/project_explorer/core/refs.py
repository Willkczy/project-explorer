"""Read-only access to committed branches that the project policy allows.

Every branch name, HEAD, or commit SHA from a caller is resolved to a full
commit SHA before use, so Git only receives SHAs and literal pathspecs.
File content, diffs, search lines, and commit messages are scanned for
secret-like values on every call: branches keep moving after the startup
preflight, and older versions were never part of it.
"""

from __future__ import annotations

import re
import time
from pathlib import PurePosixPath

from . import access, files, paths, search, settings, worktrees
from .git import UNREADABLE_NOTE, _run_git, get_git_status_data
from .policy import is_branch_name
from .read import (
    MAX_FILE_BYTES,
    _validate_relative_read_path,
    refuse_secret,
    render_line_range,
    validate_line_range,
)
from .secret_scan import WITHHELD, find_secret
from .secret_scan import withhold as _scrub

MAX_REFS = 50
MAX_NEWER_BRANCHES = 3
MAX_LOG_COMMITS = 50
MAX_BODY_CHARS = 2_000
MAX_COMPARE_FILES = 200
MAX_REF_DIFF_CHARS = 40_000
WORKTREE_STATUS_SECONDS = 4
REGULAR_FILE_MODES = {"100644", "100755"}

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CHANGED_FILES = re.compile(r"(\d+) files? changed")


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _policy():
    policy = settings.policy()
    if policy is None or not policy.refs:
        raise PermissionError("No Git refs are allowed by this project's policy")
    return policy


def _commit_of(revision: str) -> str:
    """Resolve HEAD, refs/heads/<validated name>, or a validated SHA."""
    try:
        output = _text(
            _run_git(
                [
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"{revision}^{{commit}}",
                ]
            )
        ).strip()
    except RuntimeError:
        raise ValueError("Ref not found; call list_git_refs for usable names") from None
    if not _SHA.fullmatch(output):
        raise RuntimeError("Invalid Git response")
    return output


def _allowed_branches(policy, not_merged_into: str | None = None) -> list[dict]:
    """Existing local branches that match allowed_refs, newest commit first.

    With not_merged_into (a commit SHA), only branches whose tip that commit
    cannot reach, i.e. branches with at least one commit it lacks.
    """
    filters = [] if not_merged_into is None else [f"--no-merged={not_merged_into}"]
    raw = _text(
        _run_git(
            [
                "for-each-ref",
                "--sort=-committerdate",
                *filters,
                "--format=%(refname)%00%(objecttype)%00%(objectname)%00%(committerdate:iso-strict)%00%(subject)",
                "refs/heads/",
            ]
        )
    )
    branches = []
    for line in raw.splitlines():
        fields = line.split("\0")
        if len(fields) != 5:
            raise RuntimeError("Invalid Git response")
        refname, kind, commit, date, subject = fields
        name = refname.removeprefix("refs/heads/")
        if kind == "commit" and _SHA.fullmatch(commit) and policy.allows_ref(name):
            branches.append({"name": name, "commit": commit, "date": date, "subject": subject})
    return branches


def _resolve(spec, policy) -> str:
    """Turn a caller-supplied ref into a commit SHA the policy allows."""
    if not isinstance(spec, str) or not spec or len(spec) > 200:
        raise ValueError("Invalid ref")
    if spec == "HEAD":
        return _commit_of("HEAD")
    if _SHA.fullmatch(spec.lower()):
        commit = _commit_of(spec.lower())
        tips = [_commit_of("HEAD")] + [branch["commit"] for branch in _allowed_branches(policy)]
        # Empty output means the commit is in the history of HEAD or an allowed branch.
        outside = _run_git(["rev-list", "--max-count=1", commit, "--not", *tips, "--"])
        if outside.strip():
            raise PermissionError("Commit is not in the history of HEAD or an allowed branch")
        return commit
    if not is_branch_name(spec) or not policy.allows_ref(spec):
        raise PermissionError("Ref not allowed; use HEAD, an allowed branch from list_git_refs, or a full commit SHA")
    return _commit_of(f"refs/heads/{spec}")


def _merge_base(base_commit: str, head_commit: str) -> str:
    try:
        output = _text(_run_git(["merge-base", base_commit, head_commit])).strip()
    except RuntimeError:
        raise ValueError("The two refs share no history") from None
    if not _SHA.fullmatch(output):
        raise RuntimeError("Invalid Git response")
    return output


def _validate_path(path) -> str:
    _validate_relative_read_path(path)
    if PurePosixPath(path).as_posix() != path:
        raise ValueError("Path must be a normalized relative path")
    return path


def _is_allowed_path(path: str) -> bool:
    try:
        _validate_path(path)
    except (ValueError, PermissionError):
        return False
    return True


def _tree_entry(commit: str, path: str):
    """(mode, type, object, size) for one path at a commit, or None if absent."""
    raw = _text(_run_git(["ls-tree", "-z", "-l", commit, "--", f":(literal){path}"]))
    for record in raw.split("\0"):
        meta, separator, name = record.partition("\t")
        if not separator or name != path:
            continue
        fields = meta.split()
        if len(fields) != 4:
            raise RuntimeError("Invalid Git response")
        return tuple(fields)
    return None


def _require_regular(entry) -> None:
    if entry is not None and (entry[1] != "blob" or entry[0] not in REGULAR_FILE_MODES):
        raise PermissionError("Not a regular file at this ref")


def _validate_directory(path) -> str:
    """Normalize a directory path with resolve_project_path's directory rules."""
    if not isinstance(path, str) or not path or len(path) > 512 or "\\" in path or "\x00" in path:
        raise ValueError("Invalid path")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts:
        raise PermissionError("Path traversal denied")
    if access.is_excluded_directory(parsed.as_posix()):
        raise PermissionError("Directory excluded")
    return parsed.as_posix()


def _is_allowed_directory(path: str) -> bool:
    try:
        return _validate_directory(path) == path
    except (ValueError, PermissionError):
        return False


def _directory_at(commit: str, path, validate=None) -> str:
    """The normalized path of an authorized directory committed at commit."""
    directory = (validate or _validate_directory)(path)
    if directory != ".":
        entry = _tree_entry(commit, directory)
        if entry is None:
            raise ValueError("Directory does not exist at this ref")
        if entry[0] == "120000":
            raise PermissionError("Symlink denied")
        if entry[1] != "tree":
            raise ValueError("Path is not a directory")
    return directory


def _scan_directory_at(commit: str, directory: str, budget: int):
    """One directory's children at commit, scanned like files._scan_directory.

    Symlinks, submodules, and other special entries are read but never returned.
    """
    arguments = ["ls-tree", "-z", commit]
    if directory != ".":
        arguments += ["--", f":(literal){directory}/"]
    prefix = "" if directory == "." else directory + "/"
    children = []
    used = 0
    for record in _text(_run_git(arguments)).split("\0"):
        if not record:
            continue
        if used >= budget:
            return children, used, True
        used += 1
        meta, separator, path = record.partition("\t")
        fields = meta.split()
        if not separator or len(fields) != 3:
            raise RuntimeError("Invalid Git response")
        name = path[len(prefix) :]
        if not path.startswith(prefix) or not name or "/" in name:
            continue
        if fields[1] == "tree" and fields[0] == "040000":
            children.append((name, "directory"))
        elif fields[1] == "blob" and fields[0] in REGULAR_FILE_MODES:
            children.append((name, "file"))
    return children, used, False


def _visible_at_ref(path: str, kind: str) -> bool:
    return _is_allowed_directory(path) if kind == "directory" else _is_allowed_path(path)


def _listed_at_ref(path: str, kind: str) -> bool:
    """show_all_names at a ref: the scan only yields directories and regular files Git tracks."""
    return access.is_listed_name(path, kind)


def _searchable_at_ref(commit: str, policy, directory: str, deadline: float) -> dict:
    """Capture authorized regular files under directory at commit, like collect_searchable_files.

    Only literal pathspecs reach Git: ls-tree rejects glob and exclude magic,
    so the listing is limited to the policy roots and filtered here.
    """
    roots = (*policy.directories, *policy.files)
    if directory != ".":
        if any(directory == root or directory.startswith(root + "/") for root in roots):
            roots = (directory,)
        else:
            roots = tuple(root for root in roots if root.startswith(directory + "/"))
    if not roots:
        return {"files": [], "contents": {}, "truncated": False}
    raw = _text(_run_git(["ls-tree", "-r", "-l", "-z", commit, "--", *(f":(literal){root}" for root in roots)]))
    candidates = []
    for record in raw.split("\0"):
        if not record:
            continue
        meta, separator, path = record.partition("\t")
        fields = meta.split()
        if not separator or len(fields) != 4:
            raise RuntimeError("Invalid Git response")
        mode, kind, oid, size = fields
        if kind != "blob" or mode not in REGULAR_FILE_MODES:
            continue
        if not _SHA.fullmatch(oid) or not size.isdigit():
            raise RuntimeError("Invalid Git response")
        if int(size) <= files.MAX_SEARCH_FILE_BYTES and _is_allowed_path(path):
            candidates.append((path, oid))

    # Sorted before the cap, so a truncated search is still deterministic.
    candidates.sort()
    limit = files.MAX_SEARCH_FILES
    contents = {}
    for path, oid in candidates[:limit]:
        if time.monotonic() >= deadline:
            raise TimeoutError("Search timed out")
        data = _run_git(["cat-file", "blob", oid])
        if len(data) <= files.MAX_SEARCH_FILE_BYTES:
            contents[path] = data
    return {
        "files": [path for path, _ in candidates[:limit]],
        "contents": contents,
        "truncated": len(candidates) > limit,
    }


def _commit_line(revision: str) -> dict:
    raw = _text(_run_git(["log", "-1", "--format=%H%x00%cI%x00%s", revision, "--"])).rstrip("\n")
    fields = raw.split("\0")
    if len(fields) != 3 or not _SHA.fullmatch(fields[0]):
        raise RuntimeError("Invalid Git response")
    return {"commit": fields[0], "date": fields[1], "subject": _scrub(fields[2])}


def _ref_entry(head_commit: str, branch: dict) -> dict:
    """An allowed branch with a scrubbed subject and its distance from HEAD."""
    counts = _text(
        _run_git(
            [
                "rev-list",
                "--left-right",
                "--count",
                f"{head_commit}...{branch['commit']}",
                "--",
            ]
        )
    ).split()
    if len(counts) != 2 or not all(count.isdigit() for count in counts):
        raise RuntimeError("Invalid Git response")
    return {
        **branch,
        "subject": _scrub(branch["subject"]),
        "ahead_of_head": int(counts[1]),
        "behind_head": int(counts[0]),
    }


def list_git_refs_data() -> dict:
    """HEAD plus the allowed branches that currently exist."""
    policy = _policy()
    head = _commit_line(_commit_of("HEAD"))
    try:
        symbolic = _text(_run_git(["symbolic-ref", "--quiet", "HEAD"])).strip()
    except RuntimeError:
        symbolic = ""  # detached HEAD
    name = symbolic.removeprefix("refs/heads/")
    head = {"branch": name if symbolic.startswith("refs/heads/") and is_branch_name(name) else None, **head}

    branches = _allowed_branches(policy)
    refs = [_ref_entry(head["commit"], branch) for branch in branches[:MAX_REFS]]
    if policy.allow_worktrees:
        _mark_worktrees(refs)
    return {"head": head, "refs": refs, "truncated": len(branches) > MAX_REFS}


def _mark_worktrees(refs: list[dict]) -> None:
    """Add worktree to each branch checked out in a readable linked worktree.

    uncommitted_files counts its changed files that get_git_status would list,
    readable or in unreadable; None when the count was skipped or failed, so
    one slow worktree cannot hold up the listing.
    """
    by_branch = {worktree.branch: worktree for worktree in worktrees.allowed_worktrees()}
    deadline = time.monotonic() + WORKTREE_STATUS_SECONDS
    for ref in refs:
        worktree = by_branch.get(ref["name"])
        if worktree is None:
            continue
        mark = {"uncommitted_files": None}
        if time.monotonic() < deadline:
            try:
                with paths.reading_worktree(worktree):
                    status = get_git_status_data()
            except (RuntimeError, ValueError, PermissionError, OSError):
                pass
            else:
                mark["uncommitted_files"] = len(status["entries"]) + len(status.get("unreadable", []))
                if status["truncated"]:
                    mark["truncated"] = True
        ref["worktree"] = mark


def newer_branches_data() -> dict:
    """Allowed branches with commits that HEAD lacks, newest first.

    Returns no branches when the policy allows no refs.
    """
    try:
        policy = _policy()
    except PermissionError:
        return {"branches": [], "total": 0}
    head_commit = _commit_of("HEAD")
    branches = _allowed_branches(policy, not_merged_into=head_commit)
    return {
        "branches": [_ref_entry(head_commit, branch) for branch in branches[:MAX_NEWER_BRANCHES]],
        "total": len(branches),
    }


def get_git_log_data(ref: str, base: str | None = None, limit: int = 20) -> dict:
    """Commits on ref, newest first; with base, only commits that base lacks."""
    policy = _policy()
    if type(limit) is not int or not 1 <= limit <= MAX_LOG_COMMITS:
        raise ValueError(f"limit must be between 1 and {MAX_LOG_COMMITS}")
    commit = _resolve(ref, policy)
    arguments = ["log", "-z", f"--max-count={limit + 1}", "--format=%H%x00%P%x00%cI%x00%s%x00%b", commit]
    base_commit = None
    if base is not None:
        base_commit = _resolve(base, policy)
        arguments.append(f"^{base_commit}")
    arguments.append("--")

    tokens = _text(_run_git(arguments)).split("\0")
    if tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 5:
        raise RuntimeError("Invalid Git log response")

    commits = []
    for index in range(0, len(tokens), 5):
        sha, parents, date, subject, body = tokens[index : index + 5]
        if not _SHA.fullmatch(sha.lstrip("\n")):
            raise RuntimeError("Invalid Git log response")
        body = body.strip()
        withheld = find_secret(subject + "\n" + body) is not None
        commits.append(
            {
                "commit": sha.lstrip("\n"),
                "parents": parents.split(),
                "date": date,
                "subject": WITHHELD if withheld else subject,
                "body": WITHHELD if withheld else body[:MAX_BODY_CHARS],
                "body_truncated": not withheld and len(body) > MAX_BODY_CHARS,
            }
        )
    return {
        "ref": ref,
        "commit": commit,
        "base": base,
        "base_commit": base_commit,
        "commits": commits[:limit],
        "truncated": len(commits) > limit,
    }


def compare_git_refs_data(head: str, base: str = "HEAD") -> dict:
    """Authorized files that head changed since it split from base.

    Under show_all_names, changed files the policy does not share are
    returned by name in unreadable.
    """
    policy = _policy()
    names = access.shows_all_names()
    head_commit = _resolve(head, policy)
    base_commit = _resolve(base, policy)
    merge_base = _merge_base(base_commit, head_commit)

    shortstat = _text(_run_git(["diff", "--shortstat", "--no-renames", merge_base, head_commit, "--"]))
    match = _CHANGED_FILES.search(shortstat)
    total = int(match.group(1)) if match else 0

    pathspecs = policy.name_pathspecs() if names else policy.git_status_pathspecs()
    raw = _text(
        _run_git(
            [
                "diff",
                "--raw",
                "--numstat",
                "-z",
                "--no-renames",
                "--no-abbrev",
                "--no-ext-diff",
                "--no-textconv",
                merge_base,
                head_commit,
                "--",
                *pathspecs,
            ]
        )
    )
    tokens = raw.split("\0")
    changes = []
    index = 0
    while index < len(tokens) and tokens[index].startswith(":"):
        header = tokens[index].split(" ")
        if len(header) != 5 or index + 1 >= len(tokens):
            raise RuntimeError("Invalid Git diff response")
        old_mode, new_mode, status = header[0][1:], header[1], header[4]
        changes.append((tokens[index + 1], status, old_mode if status == "D" else new_mode))
        index += 2
    stats = {}
    for token in tokens[index:]:
        if not token:
            continue
        fields = token.split("\t", 2)
        if len(fields) != 3:
            raise RuntimeError("Invalid Git diff response")
        added, deleted, path = fields
        stats[path] = (
            None if added == "-" else int(added),
            None if deleted == "-" else int(deleted),
        )

    readable = []
    unreadable = []
    for path, status, mode in changes:
        if mode not in REGULAR_FILE_MODES:
            continue
        if _is_allowed_path(path):
            target = readable
        elif names and access.is_listed_name(path, "file"):
            target = unreadable
        else:
            continue
        additions, deletions = stats.get(path, (None, None))
        target.append({"path": path, "status": status, "additions": additions, "deletions": deletions})

    result = {
        "base": base,
        "head": head,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "merge_base": merge_base,
        "files": readable[:MAX_COMPARE_FILES],
        "filtered_count": max(total - len(readable) - len(unreadable), 0),
        "truncated": len(readable) > MAX_COMPARE_FILES or len(unreadable) > MAX_COMPARE_FILES,
    }
    if names:
        result["unreadable"] = unreadable[:MAX_COMPARE_FILES]
        if unreadable:
            result["unreadable_note"] = UNREADABLE_NOTE
    return result


def get_git_ref_diff_data(head: str, path: str, base: str = "HEAD") -> dict:
    """One authorized file's diff from the merge-base of base and head to head."""
    policy = _policy()
    _validate_path(path)
    head_commit = _resolve(head, policy)
    base_commit = _resolve(base, policy)
    merge_base = _merge_base(base_commit, head_commit)

    entries = [_tree_entry(commit, path) for commit in (merge_base, head_commit)]
    for entry in entries:
        _require_regular(entry)
    if entries == [None, None]:
        raise ValueError("Path does not exist at either version")

    output = _text(
        _run_git(
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--no-color",
                "--unified=3",
                merge_base,
                head_commit,
                "--",
                f":(literal){path}",
            ]
        )
    )
    refuse_secret(output, "Diff", "diff line")
    return {
        "base": base,
        "head": head,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "merge_base": merge_base,
        "path": path,
        "diff": output[:MAX_REF_DIFF_CHARS],
        "truncated": len(output) > MAX_REF_DIFF_CHARS,
    }


def read_file_at_ref_data(ref: str, path: str, start_line: int = 1, end_line: int | None = None) -> dict:
    """Read a bounded line range of one authorized file as committed at ref."""
    policy = _policy()
    end_line = validate_line_range(start_line, end_line)
    _validate_path(path)
    commit = _resolve(ref, policy)

    entry = _tree_entry(commit, path)
    if entry is None:
        raise ValueError("File does not exist at this ref")
    _require_regular(entry)
    mode, kind, oid, size = entry
    if not _SHA.fullmatch(oid) or not size.isdigit():
        raise RuntimeError("Invalid Git response")
    if int(size) > MAX_FILE_BYTES:
        raise ValueError("File exceeds size limit")

    data = _run_git(["cat-file", "blob", oid])
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("File exceeds size limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("File is not valid UTF-8") from None
    refuse_secret(text, "File", "line")

    return {"ref": ref, "commit": commit, **render_line_range(path, data, start_line, end_line)}


def _tree_root_at_ref(path) -> str:
    """The tree's starting directory: authorized, or under show_all_names listed by name."""
    try:
        return _validate_directory(path)
    except PermissionError:
        directory = PurePosixPath(path).as_posix()
        if directory != "." and access.is_listed_name(directory, "directory"):
            return directory
        raise


def get_project_tree_at_ref_data(ref: str, path: str = ".", max_depth: int = 2) -> dict:
    """The project tree as committed at ref, with the working-tree tree's rules and limits."""
    policy = _policy()
    files.check_tree_depth(max_depth)
    _tree_root_at_ref(path)
    commit = _resolve(ref, policy)
    directory = _directory_at(commit, path, _tree_root_at_ref)

    entries, truncated = files.walk_tree(
        PurePosixPath(directory),
        max_depth,
        lambda relative_dir, budget: _scan_directory_at(commit, relative_dir.as_posix(), budget),
        _visible_at_ref,
        _listed_at_ref if access.shows_all_names() else None,
    )
    return {
        "ref": ref,
        "commit": commit,
        "path": path,
        "max_depth": max_depth,
        "entries": entries,
        "truncated": truncated,
    }


def search_project_at_ref_data(
    ref: str,
    query: str,
    path: str = ".",
    case_sensitive: bool = False,
    whole_word: bool = False,
    context_lines: int = 0,
) -> dict:
    """Search authorized files as committed at ref, with the working-tree search's rules."""
    policy = _policy()
    needle = search.validate_query(query)
    search.validate_options(case_sensitive, whole_word, context_lines)
    _validate_directory(path)
    deadline = time.monotonic() + search.TIMEOUT_SECONDS
    commit = _resolve(ref, policy)
    listing = _searchable_at_ref(commit, policy, _directory_at(commit, path), deadline)
    return {
        "ref": ref,
        "commit": commit,
        **search.search_listing(
            needle,
            listing,
            deadline,
            case_sensitive=case_sensitive,
            whole_word=whole_word,
            context_lines=context_lines,
            scrub=_scrub,
        ),
    }

"""The tool surface: every tool's name, parameters and the description a model reads.

Each function here is one tool. The stdio server registers them as they are;
the HTTP bridge builds a forwarding tool from each one's signature and
docstring, so the two can never drift apart.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations

from .files import get_project_tree_data, list_directory_data
from .git import get_git_diff_data, get_git_status_data
from .read import read_project_file_content
from .refs import (
    compare_git_refs_data,
    get_git_log_data,
    get_git_ref_diff_data,
    get_project_tree_at_ref_data,
    list_git_refs_data,
    newer_branches_data,
    read_file_at_ref_data,
    search_project_at_ref_data,
)
from .search import search_project_files
from .worktrees import selected

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _with_newer_branches(result: dict) -> dict:
    """Flag allowed branches with commits HEAD lacks, so a stale checkout is noticed.

    Best-effort: without such branches, or on any Git or policy error,
    the result is returned unchanged.
    """
    try:
        newer = newer_branches_data()
    except (RuntimeError, ValueError, PermissionError, OSError):
        return result
    branches = newer["branches"]
    if not branches:
        return result

    latest = branches[0]
    count = latest["ahead_of_head"]
    note = (
        f"The checked-out branch is not the newest work: {latest['name']} has "
        f"{count} commit{'' if count == 1 else 's'} not in HEAD "
        f"(latest {latest['commit'][:7]}, {latest['date']}). "
        "Read committed work with compare_git_refs, read_file_at_ref and get_git_log."
    )
    hidden = newer["total"] - len(branches)
    if hidden > 0:
        note += (
            f" Call list_git_refs to see {hidden} more branch{'' if hidden == 1 else 'es'} with commits not in HEAD."
        )
    return {**result, "newer_branches": branches, "note": note}


def _in_worktree(worktree: str | None, read):
    """Run read() in the worktree that has branch worktree checked out, naming it in the result.

    None reads the main working tree, as before.
    """
    if worktree is None:
        return read()
    with selected(worktree):
        return {"worktree": worktree, **read()}


def _ref_or_worktree(ref, worktree) -> None:
    if ref is not None and worktree is not None:
        raise ValueError("Pass ref for committed files or worktree for uncommitted ones, not both")


# The working tree: the files as they are now, uncommitted changes included.


def list_directory(path: str = ".", worktree: str | None = None) -> dict:
    """List authorized entries in one project directory.

    Files with readable: false are listed by name only; their content cannot be read.
    With worktree (a branch list_git_refs marks with worktree), list that worktree's files.
    """
    return _in_worktree(worktree, lambda: list_directory_data(path=path))


def get_project_tree(
    path: str = ".",
    max_depth: int = 2,
    ref: str | None = None,
    worktree: str | None = None,
) -> dict:
    """Use first to explore the authorized project structure; maximum depth is 3.

    With ref (HEAD, an allowed branch name, or a full commit SHA), list the
    files committed at that ref instead of the working tree. With worktree
    (a branch list_git_refs marks with worktree), list that worktree's files,
    uncommitted ones included. Pass ref or worktree, not both. Files with
    readable: false are listed by name only; their content cannot be read.
    """
    _ref_or_worktree(ref, worktree)
    if ref is not None:
        return get_project_tree_at_ref_data(ref=ref, path=path, max_depth=max_depth)
    if worktree is not None:
        return _in_worktree(worktree, lambda: get_project_tree_data(path=path, max_depth=max_depth))
    return _with_newer_branches(get_project_tree_data(path=path, max_depth=max_depth))


def search_project(
    query: str,
    ref: str | None = None,
    path: str = ".",
    case_sensitive: bool = False,
    whole_word: bool = False,
    context_lines: int = 0,
    worktree: str | None = None,
) -> dict:
    """Find a fixed string in authorized source files, ignoring case unless case_sensitive is true.

    path limits the search to one directory; whole_word matches only at word
    boundaries; context_lines (0-3) adds up to that many lines before and after
    each match, from the same file only. With ref (HEAD, an allowed branch name,
    or a full commit SHA), search the files committed at that ref instead of
    the working tree; with worktree (a branch list_git_refs marks with worktree),
    search that worktree's files, uncommitted changes included. Pass ref or
    worktree, not both. At most 20 matches, in file path order; when more exist,
    files_with_matches lists every matching file with its total and shown counts.
    """
    _ref_or_worktree(ref, worktree)
    options = {
        "path": path,
        "case_sensitive": case_sensitive,
        "whole_word": whole_word,
        "context_lines": context_lines,
    }
    if ref is not None:
        return search_project_at_ref_data(ref=ref, query=query, **options)
    return _in_worktree(worktree, lambda: search_project_files(query, **options))


def read_project_file(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    worktree: str | None = None,
) -> dict:
    """Read a relative file path and return its numbered body directly as text.

    Lines are 1-based and inclusive. One call returns at most 400 lines and
    40,000 characters; a long or dense file stops early with has_more=true.
    end_line may be omitted to read up to 400 lines from start_line.
    If has_more is true, call again with start_line = end_line + 1 and repeat
    until has_more is false before describing the file.
    The text content is the file body; structuredContent has the same body,
    path, line range, total_lines, has_more, and truncated fields.
    With worktree (a branch list_git_refs marks with worktree), read the file
    as it is now in that worktree, uncommitted changes included; pass the
    same worktree when continuing.
    """
    return _in_worktree(
        worktree,
        lambda: read_project_file_content(
            path=path,
            start_line=start_line,
            end_line=end_line,
        ),
    )


def get_git_status(worktree: str | None = None) -> dict:
    """Inspect staged, unstaged, and untracked changes in authorized source files.

    Changed files in unreadable are named only: their diffs cannot be read.
    Tell the user which ones you could not read. With worktree (a branch
    list_git_refs marks with worktree), inspect that worktree's uncommitted changes.
    """
    if worktree is not None:
        return _in_worktree(worktree, get_git_status_data)
    return _with_newer_branches(get_git_status_data())


def get_git_diff(
    path: str,
    staged: bool = False,
    worktree: str | None = None,
) -> dict:
    """Read one authorized file's diff. staged=false uses working tree; true uses index.

    With worktree (a branch list_git_refs marks with worktree), diff the file in that worktree.
    """
    return _in_worktree(
        worktree,
        lambda: get_git_diff_data(
            path=path,
            staged=staged,
        ),
    )


# Committed branches. Usable only when the project policy lists allowed_refs.
# A ref is HEAD, an allowed branch name, or a full commit SHA in their history.


def list_git_refs() -> dict:
    """List HEAD and the committed branches this project allows, newest first.

    Each branch shows its commit, date, subject, and how many commits it is
    ahead of and behind HEAD. Call this first to find work on other branches.
    A branch checked out in a readable linked worktree also has worktree, with
    uncommitted_files; pass its name as worktree to read those uncommitted files.
    A branch the user names that is not listed here is not available: say so
    before reading another branch. Names may contain slashes, like name/feature.
    """
    return list_git_refs_data()


def get_git_log(
    ref: str,
    base: str | None = None,
    limit: int = 20,
) -> dict:
    """List commits on ref, newest first, with full SHAs, parents, subject and body.

    ref and base accept HEAD, an allowed branch name, or a full commit SHA.
    With base, only commits that base does not have are listed. limit is 1-50.
    """
    return get_git_log_data(ref=ref, base=base, limit=limit)


def compare_git_refs(
    head: str,
    base: str = "HEAD",
) -> dict:
    """List authorized files head changed since it split from base, like a PR's file list.

    Each file has status (A, M, D, T), additions, and deletions. unreadable, when
    present, lists changed files that are named but not shared, in the same shape;
    their diffs cannot be read, so tell the user which ones you could not read.
    filtered_count is the number of changed files not named at all.
    """
    return compare_git_refs_data(head=head, base=base)


def get_git_ref_diff(
    head: str,
    path: str,
    base: str = "HEAD",
) -> dict:
    """Read one authorized file's diff from the merge-base of base and head to head.

    At most 40,000 characters; if truncated is true, read the whole file with
    read_file_at_ref instead.
    """
    return get_git_ref_diff_data(head=head, path=path, base=base)


def read_file_at_ref(
    ref: str,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> dict:
    """Read a relative file path as committed at ref and return its numbered body as text.

    ref accepts HEAD, an allowed branch name, or a full commit SHA. Limits,
    optional end_line, and has_more work like read_project_file: at most 400
    lines and 40,000 characters per call. When continuing, pass the returned
    commit as ref and set start_line = end_line + 1 until has_more is false.
    """
    return read_file_at_ref_data(
        ref=ref,
        path=path,
        start_line=start_line,
        end_line=end_line,
    )


TOOLS = (
    list_directory,
    get_project_tree,
    search_project,
    read_project_file,
    get_git_status,
    get_git_diff,
    list_git_refs,
    get_git_log,
    compare_git_refs,
    get_git_ref_diff,
    read_file_at_ref,
)
TOOL_NAMES = frozenset(tool.__name__ for tool in TOOLS)

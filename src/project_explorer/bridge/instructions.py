"""What the server tells a model about itself when a client connects.

Clients differ in when they read this again: ChatGPT keeps its copy until the
connector is refreshed, so nothing here may go stale while the server runs.
"""

SYNTHETIC = "This server exposes a synthetic Git repository for a read-only demo. "
ONE_PROJECT = "This server exposes authorized source files from one local Git working tree, read-only. "
# No project names here: a list would go stale in a cached copy when a project is added.
SEVERAL_PROJECTS = (
    "This server exposes authorized source files from several local Git working trees, read-only. "
    "Every tool except list_projects takes project, the name of one of them; call list_projects "
    "first to get the current names. Paths, branch names, and commit SHAs belong to "
    "the project they came from; never pass them to another project. If the user names a project "
    "that list_projects does not list, say so instead of reading another project. When an answer "
    "covers more than one project, say which project each statement comes from. "
)
USAGE = (
    "Use get_project_tree and get_git_status first, then search_project, "
    "read_project_file, and get_git_diff. All paths are relative to the "
    "selected repository. read_project_file returns numbered file text directly "
    "in text content and the same body in structuredContent.content. "
    "Use that text as the file body. Each call returns at most 400 lines and "
    "40,000 characters; end_line may be omitted to read up to 400 lines from start_line. "
    "When has_more is true, keep calling read_project_file with "
    "start_line set to end_line + 1 until has_more is false before you describe, "
    "summarize, or draw conclusions about that file. Never guess what unread lines "
    "contain; if you stop early, say which line range you actually read. staged=false reads unstaged changes; staged=true "
    "reads changes in the index. Excluded files and runtime data cannot be read through these tools. "
    "A project may also list files it does not share: they appear with readable: false in "
    "get_project_tree and list_directory, and in unreadable in get_git_status and compare_git_refs. "
    "Their content cannot be read, so do not try. When a changed file is in unreadable, tell the user "
    "which files you could not read instead of leaving them out. "
    "Without ref, the tools above show only the checked-out branch. Work committed on other branches, "
    "such as a coding agent's worktree branch, is read with list_git_refs (find branch names), "
    "compare_git_refs (files a branch changed since it split from HEAD), get_project_tree and "
    "search_project with ref (list or search the branch's files), read_file_at_ref, "
    "get_git_ref_diff, and get_git_log. These show committed content only. read_file_at_ref has "
    "the same 400-line and has_more rules as read_project_file; when continuing a read, pass the "
    "returned commit SHA as ref so every part comes from the same version. Before describing a "
    "branch's progress, check list_git_refs instead of assuming the checked-out branch is current. "
    "Branch names can contain slashes, such as name/feature; never report a branch name as the "
    "repository. When the user names a branch, "
    "pass that exact name as ref before trying any other branch. If the call fails with Ref not found "
    "or Ref not allowed, or list_git_refs does not list the name, tell the user that branch is not "
    "available before reading another ref instead, and say which ref and commit the answer comes from. "
    "Uncommitted work in a linked worktree, such as a coding agent's before it commits, is read by "
    "passing the worktree's branch name as worktree to get_project_tree, list_directory, search_project, "
    "read_project_file, get_git_status, and get_git_diff; list_git_refs marks branches that have a "
    "readable worktree with worktree and uncommitted_files. worktree shows the files as they are now, "
    "ref shows what was committed; when describing a worktree, say that its changes are not committed "
    "and that they may still change."
)


def instructions(*, synthetic: bool, several: bool) -> str:
    scope = SEVERAL_PROJECTS if several else SYNTHETIC if synthetic else ONE_PROJECT
    return scope + USAGE

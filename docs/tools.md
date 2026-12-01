# Tools

The server offers eleven tools. All are read-only and all paths are relative to the repository root. Each tool is defined once, in [`core/tools.py`](../src/project_explorer/core/tools.py), and that definition is what both the stdio server and the HTTP bridge expose.

## Working tree

These read the files as they are now, uncommitted changes included.

| Tool | Parameters | Returns |
| --- | --- | --- |
| `list_directory` | `path="."`, `worktree` | Up to 50 entries of one directory: `name`, `type`, `path`. |
| `get_project_tree` | `path="."`, `max_depth=2`, `ref`, `worktree` | Up to 100 entries, at most 3 levels deep: `path`, `type`, `depth`. |
| `search_project` | `query`, `path="."`, `case_sensitive=false`, `whole_word=false`, `context_lines=0`, `ref`, `worktree` | Up to 20 matches: `path`, `line`, `content`. |
| `read_project_file` | `path`, `start_line=1`, `end_line`, `worktree` | Numbered lines, with `total_lines`, `has_more` and `truncated`. |
| `get_git_status` | `worktree` | Staged, unstaged and untracked changes among shared files. |
| `get_git_diff` | `path`, `staged=false`, `worktree` | The diff of one file: working tree against index, or index against `HEAD`. |

## Committed branches

These work only when the policy lists [`allowed_refs`](policy.md#branches-allowed_refs). A ref is `HEAD`, an allowed branch name, or a full commit SHA in their history.

| Tool | Parameters | Returns |
| --- | --- | --- |
| `list_git_refs` | none | `HEAD` and the allowed branches, with how far each is ahead of and behind `HEAD`. |
| `get_git_log` | `ref`, `base`, `limit=20` | Up to 50 commits, newest first. With `base`, only commits that `base` lacks. |
| `compare_git_refs` | `head`, `base="HEAD"` | The shared files `head` changed since it split from `base`, with added and deleted line counts. |
| `get_git_ref_diff` | `head`, `path`, `base="HEAD"` | One file's diff from the merge base to `head`. |
| `read_file_at_ref` | `ref`, `path`, `start_line=1`, `end_line` | A file as committed at `ref`, in the same form as `read_project_file`, plus the resolved `commit`. |

`get_project_tree` and `search_project` also take `ref` to list or search the files committed at that ref. Pass `ref` or `worktree`, never both: `ref` reads what was committed, `worktree` reads the files as they are now.

## Reading files

- Lines are numbered from 1 and ranges are inclusive.
- One call returns at most 400 lines and 40,000 characters. `end_line` may be omitted to read up to 400 lines from `start_line`.
- When `has_more` is true, continue with `start_line = end_line + 1`.
- A line longer than 2,000 characters is cut and marked; `truncated` is then true.
- Files over 256,000 bytes and files that are not UTF-8 are refused.
- When continuing a `read_file_at_ref`, pass the returned `commit` as `ref`. A branch name can move between two calls; a SHA cannot.

## Searching

- `query` is a fixed string, not a pattern. Matching ignores case unless `case_sensitive` is true. `whole_word` matches at word boundaries only.
- `path` limits the search to one directory. A file path is an error.
- `context_lines` (0 to 3) adds that many lines before and after each match, from the same file only.
- A search considers at most 100 files of at most 64 KiB each and runs for at most 5 seconds. Binary files and files that are not UTF-8 are skipped.
- Matches are returned in file path order. When there are more than 20, `truncated` is true and `files_with_matches` gives the total and shown count for every file with a match, so a file whose matches were all cut is still named.

## Git

- `get_git_status` lists at most 100 entries. A deleted file is listed, but its diff cannot be read.
- `get_git_diff` returns at most 12,000 characters; `get_git_ref_diff` at most 40,000. `truncated` says when a diff was cut.
- `get_git_diff` does not cover untracked files; read those with `read_project_file`.
- `compare_git_refs` returns at most 200 files. `filtered_count` is the number of changed files that are neither shared nor named.
- When an allowed branch has commits that `HEAD` lacks, `get_git_status` and `get_project_tree`, called without `ref` or `worktree`, add `newer_branches` and a `note`, so a stale checkout is noticed at the start of a conversation.
- Every Git command runs for at most 5 seconds with at most 256,000 bytes of output.

## Policy switches that change results

- With [`show_all_names`](policy.md#names-of-unshared-files-show_all_names), tree and directory entries carry `readable`, and `get_git_status` and `compare_git_refs` add `unreadable`.
- With [`allow_worktrees`](policy.md#uncommitted-work-in-worktrees-allow_worktrees), the six working-tree tools accept `worktree`, and `list_git_refs` marks each branch that has a readable worktree with `worktree: {"uncommitted_files": N}`. The count is `null` when the status failed, or when the 4 seconds allowed for all worktrees in one call had run out.

## Secret-like values

Content read from a branch or a worktree is scanned before it is returned. A file or diff that contains a private key header, a provider token (`sk-…`, `gsk_…`, `gh?_…`, `AIza…`) or an AWS access key ID is refused. A commit message or a search line that contains one is replaced by `[withheld: contains a secret-like value]`. The main working tree is scanned once, before `serve` starts. See [security.md](security.md#secrets) for what this does not catch.

## Errors

A failed call returns `isError: true` with the text `Error executing tool <name>: <reason>`, for example:

- `File not allowed`
- `Path is not a directory`
- `Ref not found; call list_git_refs for usable names`
- `Ref not allowed; use HEAD, an allowed branch from list_git_refs, or a full commit SHA`

For an error raised inside a tool, only reasons written in this code base are shown, up to 200 characters. Operating-system errors, which often contain absolute host paths, and unexpected exceptions return `Error executing tool <name>` alone.

Arguments that do not match a tool's schema are rejected before the tool runs. The MCP SDK reports those with its own validation text, which can be longer and repeats the rejected value.

## Differences over HTTP

The stdio server returns each result as one JSON object. The HTTP bridge forwards results unchanged, with two additions:

- **File reads are plain text.** `read_project_file` and `read_file_at_ref` return the numbered lines as the text content, and the full JSON object as `structuredContent`. When a read was partial, or the branch moved since an earlier read through the same name, a bracketed note follows the body in the same text block. It states what was left out and gives the exact call that continues the read.
- **Several projects.** When `serve` runs with more than one project, every tool takes a required `project` argument and `list_projects` returns the names. With one project the tools are exactly as listed above.

The bridge allows 4 concurrent calls per project and gives each call 10 seconds.

# Policy

A policy is a JSON file that says which files of one repository are shared. It is an allowlist: a file is readable only if the policy names it or its directory, and a directory added to the repository later is not shared until the policy says so.

```json
{
  "version": 1,
  "name": "my-project",
  "allowed_directories": ["src"],
  "allowed_files": ["README.md", "pyproject.toml", "docs/ARCHITECTURE.md"],
  "allowed_extensions": [".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".css", ".html"],
  "excluded_directories": ["data", "uploads", "logs", "tests", "fixtures"],
  "allowed_refs": [],
  "show_all_names": false,
  "allow_worktrees": false
}
```

Start from [`policies/project.example.json`](../policies/project.example.json). Files named `policies/*.json` are ignored by Git, except `*.example.json`, so a policy that describes a private repository is not committed by accident.

Check a policy with `project-explorer preview --root <repo> --policy <file>`. It prints every shared file and a summary, and writes nothing.

## Fields

| Field | Required | Meaning |
| --- | --- | --- |
| `version` | yes | Always `1`. |
| `name` | yes | The project name: 1 to 64 letters, digits, `_` or `-`. |
| `allowed_directories` | yes | Directories whose files are shared when their extension is in `allowed_extensions`. Subdirectories are included. |
| `allowed_files` | yes | Exact file paths to share, even when their directory is not in `allowed_directories` and their extension is not in `allowed_extensions`. `excluded_directories` and the global rules still apply. |
| `allowed_extensions` | yes | Extensions shared inside `allowed_directories`, such as `.py`. At least one. |
| `excluded_directories` | yes | Directory names, not paths, that are closed wherever they appear. |
| `allowed_refs` | no | Local branches whose committed files may be read. Empty disables the branch tools. |
| `show_all_names` | no | List the names of files that are not shared, marked unreadable. |
| `allow_worktrees` | no | Read the uncommitted files of linked worktrees on an allowed branch. |

Paths are relative to the repository root, use `/`, and may not contain `..` or wildcards. At least one of `allowed_directories` and `allowed_files` must be non-empty. An unknown field makes the policy invalid.

Of the files without an extension, only `Dockerfile`, `Makefile`, `Justfile`, `Gemfile` and `LICENSE` can be shared, and only when `allowed_files` lists them. Any other file without an extension, such as `Procfile`, cannot be shared.

## Global rules

These apply to every project and no policy can override them.

- **Extensions.** Only source and text formats are readable, for example `.py`, `.ts`, `.go`, `.rs`, `.md`, `.json`, `.yaml`, `.toml`, `.sql` and `.sh`. An extension in `allowed_extensions` that is not on the global list has no effect. The full list is `ALLOWED_EXTENSIONS` in [`core/access.py`](../src/project_explorer/core/access.py).
- **Directories.** `.git`, `.ssh`, `.aws`, `.venv`, `venv`, `node_modules`, `__pycache__`, `.next`, `dist`, `build`, `coverage`, `.pytest_cache` and `.mypy_cache` are closed, and so is every directory whose name starts with a dot, except `.github` at the repository root.
- **File names.** `.env*`, `.npmrc`, `.pypirc`, `.netrc`, `id_rsa`, `id_ed25519` and `authorized_keys` are closed. So are names such as `secrets.py`, `credentials.json`, `password_store.py` or `token-cache.json`: a name that is one of `secret`, `credential`, `password`, `token` (singular or plural), `private_key` or `service_account`, or that word followed by `.`, `_` or `-`. Key files such as `.pem`, `.key` and `.p12` are closed, and so are dotfiles other than `.gitignore`, `.dockerignore` and `.editorconfig`.
- **Links.** Symbolic links are never followed or listed. When a branch is read, submodule entries are skipped as well.

## Branches: `allowed_refs`

By default the tools read the working tree of the main checkout only. `allowed_refs` also opens committed work on other local branches, through `list_git_refs`, `get_git_log`, `compare_git_refs`, `get_git_ref_diff` and `read_file_at_ref`, and through the `ref` parameter of `get_project_tree` and `search_project`.

```json
"allowed_refs": ["main", "release", "agent/*"]
```

- Each entry is a local branch name. Tags, remote branches and names starting with `refs/` are not accepted.
- `*` matches within one path segment: `agent/*` matches `agent/feature` but not `agent/a/b`. No pattern crosses a `/`: `**` is accepted but means the same as `*`. `?` and `[]` make the policy invalid.
- A tool accepts `HEAD`, an allowed branch, or a full commit SHA that is in the history of `HEAD` or of an allowed branch. Allowing a branch therefore allows its whole history.
- A wildcard also covers branches created later. List branches one by one to share only specific ones.
- `allowed_refs` chooses the versions that can be read. Which files are readable is still decided by the rest of the policy and the global rules.

## Names of unshared files: `show_all_names`

Without this switch a file the policy does not share is invisible: a model cannot tell "does not exist" from "hidden", and may describe a change as complete when part of it was out of sight.

With `"show_all_names": true`:

- `get_project_tree` and `list_directory` mark every file with `readable`. A file with `readable: false` cannot be read or diffed.
- `get_git_status` and `compare_git_refs` list changed files that are not shared under `unreadable`.
- The names come from Git: tracked files, and new files that `.gitignore` does not ignore.

These stay hidden by name as well: `excluded_directories`, the directories and file names the global rules close, symbolic links, files that `.gitignore` ignores, and names that look like a secret. A file that is closed only because of its extension, such as an image or a `.csv` file, is listed by name.

File names are sent to the assistant. Leave the switch off, or exclude the directories concerned, when names themselves are sensitive, for example files named after people.

## Uncommitted work in worktrees: `allow_worktrees`

A coding agent often works in a linked worktree (`git worktree add`). Until it commits, the branch tools see nothing of that work. With `"allow_worktrees": true` the six working-tree tools take a `worktree` parameter, the name of the branch the worktree has checked out, and read that worktree's files as they are now.

- Only worktrees on a branch that matches `allowed_refs` are readable, so this switch needs `allowed_refs`. A worktree with a detached `HEAD` is not readable.
- Every read, diff and search hit from a worktree is scanned for secret-like values before it is returned, because its files change while the server runs.
- `serve` mounts the worktree directories read-only when it starts. If every subdirectory of a directory is one of this repository's worktrees, and the directory is not your home directory, it is mounted whole and worktrees created there later are readable without a restart. Any other worktree needs a restart of `serve` to become readable.

## Changing a policy

Edit the file and run `prepare` again with the same `--root` and `--policy`. It checks the policy, shows which files were added and removed, and updates the project. Then restart `serve`. Do not edit the copy under the state directory; `prepare` overwrites it.

# Changelog

Changes that users need to act on are marked: **rebuild** means run `project-explorer build` again, **refresh** means refresh the connection in the assistant so that it reads the tools again.

## 0.1.0 (unreleased)

First public release.

- Eleven read-only tools over MCP: directory listing, project tree, fixed-string search, line-range reads, Git status and diff, and for allowed branches the ref list, log, comparison, diff and file reads.
- Per-project allowlist policies on top of global rules, with optional `allowed_refs`, `show_all_names` and `allow_worktrees`.
- A backend that runs in a container without network access, and an HTTP bridge on the host that verifies OAuth access tokens for listed users.
- `serve` for one or several projects behind one URL, with optional ngrok, and `serve --local` for a client on the same machine.
- One command, `project-explorer`, with `preview`, `prepare`, `check`, `serve`, `build` and `demo`.
- Project state in `$PROJECT_EXPLORER_HOME`, by default `~/.project-explorer`.

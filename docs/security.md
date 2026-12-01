# Security

Project Explorer exists to show an assistant some of a private repository. This page says what it protects, how, and where the protection ends. To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## What it is for

- **Share only what the policy names.** A file is readable only when the policy and the global rules both allow it.
- **Only you can connect.** Over HTTPS, a request needs a valid token for one of the user IDs you list.
- **Reading is all it does.** There is no tool that writes, runs a command or fetches a URL.

## What leaves your machine

Everything a tool returns is sent to the assistant you connected: file content, search hits, diffs, commit messages and, with `show_all_names`, the names of unshared files. Read-only means the tools change nothing. It does not mean the data stays local. What the assistant's provider does with it is governed by that provider's terms, not by this project.

A diff or an old commit can contain content that has since been removed from a file. Allowing a branch allows its whole history.

## Layers

**Policy and global rules.** The backend resolves every path inside the repository root, refuses `..`, absolute paths and symbolic links in any component, and then applies the [global rules and the policy](policy.md). The global rules cannot be overridden.

**File reads.** A file is opened one directory at a time through directory file descriptors with `O_NOFOLLOW`, must be a regular file, and its device and inode are compared with the path that was authorized. Swapping a file or a parent directory for a symbolic link between the check and the read is refused.

**Search.** Candidate files are read through the same checks into memory, and that snapshot is what ripgrep searches, over standard input. ripgrep is never given a path in the repository.

**Git.** Git runs with a fixed environment, without system or user configuration, hooks, pagers or prompts, and with time and output limits; on timeout its whole process group is stopped. When serving a project, the repository's `.git/config` is hidden behind a reduced copy without filters, includes, remotes or hooks, so reading status or a diff cannot run code the repository configured.

**Container.** Each project's backend runs in its own container with no network, a read-only root file system, a read-only mount of the repository, a non-root user, no capabilities, `no-new-privileges`, limits on memory, CPU and processes, and no log driver, so tool output is not kept in container logs. The image contains only the `core` package.

**Bridge.** The bridge listens on loopback, forwards a fixed list of tools and refuses to start a backend whose tool list differs. It rejects requests whose `Host` is neither loopback nor the public URL's host, and requests whose `Origin` is anything other than `https://chatgpt.com` or loopback, and limits request size, concurrency and time per call.

**OAuth.** A token must be an RS256 JWT signed by a key from the configured JWKS, with the configured issuer, the public MCP URL as audience, an issue time and an expiry, the `project:read` scope, a client ID and a `sub` in `allowed_subjects`. `serve` reads these settings for every project before it starts any backend, and stops if they are missing.

**Preflight.** `prepare` and `serve` refuse a project when a shared file contains a secret-like value, is not UTF-8 or is larger than 256,000 bytes.

## Secrets

The scan recognises a few high-confidence formats: private key headers, some provider tokens (`sk-…`, `gsk_…`, GitHub `gh?_…`, Google `AIza…`) and AWS access key IDs.

- The main working tree is scanned before `serve` starts.
- Content from branches and worktrees is scanned on every read, because it changes while the server runs.

This is a safety net, not a secret scanner. It does not recognise passwords, connection strings, most tokens or personal data, and it does not scan Git history in advance. Keep secrets out of the directories you share, and use `excluded_directories` for data.

## The mode without authentication

`serve --local` serves a project to a program on the same machine without OAuth. Anything that can reach the port can read the project.

- It requires an explicit `--port`, refuses 8787 and 8788, the two ports the setup guide gives the OAuth mode and its tunnel, and cannot be combined with `--ngrok`.
- It accepts loopback `Host` headers only and rejects every request that carries an `Origin` header, which a web page would send.
- A tunnel that rewrites the `Host` header gets past these checks. **Never point a tunnel at this port.**
- Other programs and users on the same machine can connect to it.

The synthetic demo (`demo share`) is also unauthenticated. It serves only a repository it generates itself and accepts no path to a real one.

## What it does not protect against

- **The host.** A program that can change files on the host can change what is read. Reads are checked, not atomic snapshots of the repository.
- **Shared content.** Nothing reviews the files you chose to share. If the policy shares it, the assistant can read it.
- **Instructions inside files.** A shared file can contain text that tries to steer the assistant. The tools cannot act on such text, since they only read, but the assistant's answer can be influenced by it.
- **The assistant and its provider.** Retention, training and review of what the assistant reads are outside this project's control.
- **Completeness.** Output is bounded. A truncated result is marked, and an analysis based on it is not an analysis of the whole repository.

## The trace

Each served project keeps a local record of tool calls, readable only by you. It holds the tool name, a fixed set of arguments, the length of a search string, result sizes, timing and error status. It does not hold file content, search strings or tokens. See [setup.md](setup.md#state-directory).

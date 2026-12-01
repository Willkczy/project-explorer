# Architecture

## Two processes, one boundary

```
                host                               container (one per project)
┌──────────────────────────────────┐          ┌──────────────────────────────────┐
│ bridge    Streamable HTTP, OAuth │  stdio   │ core      tools, access rules,   │
│ launcher  profiles, preflight,   │ ───────▶ │           stdio MCP server       │
│           container command      │          │ no network, read-only mounts     │
└──────────────────────────────────┘          └──────────────────────────────────┘
        ▲ HTTPS through a tunnel                     ▲ repository, policy file
```

The backend in the container decides what may be read. The bridge on the host decides who may ask. Neither trusts the other more than it must: the backend does not see tokens or the network, and the bridge forwards a fixed list of tools and refuses a backend that offers a different one.

The source tree follows this boundary:

```
src/project_explorer/
  core/        everything that runs in the container, and nothing else is copied into the image
  bridge/      the HTTP server on the host
  launcher/    host-side setup and the serve command
  demo/        a synthetic repository and checks against it
  cli.py       the project-explorer command
```

`core` imports nothing from the other packages. The host packages import the tool definitions and the access rules from `core`, so both sides apply the same code.

## core

| Module | Role |
| --- | --- |
| `settings.py` | The repository root, the policy and the worktree mounts, read from the environment on first use. |
| `policy.py` | `ProjectPolicy`: parsing and matching of one project's allowlist. |
| `access.py` | The global rules, and their combination with a policy. |
| `paths.py` | Resolving a relative path inside the working tree, and which working tree the current call reads. |
| `read.py` | Opening a file without following links, and rendering a line range. |
| `files.py` | Walking the tree, listing a directory, collecting files to search. |
| `search.py` | Bounded ripgrep over an in-memory snapshot. |
| `git.py` | Running Git with limits; status and diff of the working tree. |
| `refs.py` | Committed branches: resolve a ref, log, compare, diff, read, tree and search. |
| `worktrees.py` | Finding and verifying mounted linked worktrees. |
| `secret_scan.py` | The secret-like patterns shared by the preflight and by per-read checks. |
| `tools.py` | The eleven tools: signature, description and implementation of each. |
| `server.py` | The stdio MCP server, and which error reasons a model may see. |

**One definition per tool.** A function in `tools.py` is the tool: its parameters are the input schema and its docstring is the description a model reads. `server.py` registers these functions. The bridge builds a forwarding tool from each function's signature and docstring. A test compares the two manifests.

**Settings are read on first use, never at import.** The server calls `settings.load()` before it accepts a call, so a missing root or an unreadable policy stops it from starting. A value that fails to load is not cached, so a broken policy can never turn into "no policy".

**Worktree selection is per call.** A `ContextVar` in `paths.py` holds the worktree a call reads. Path resolution, file reads and Git all ask `paths.project_root()`, so one call cannot read from two trees.

**Git inside the container.** A linked worktree's own `.git` file names a host path, which does not exist in the container. Git is therefore pointed at `.git/worktrees/<id>` of the main repository directly, after checking that the mounted directory's `.git` file names the same `<id>`.

**Reading a ref without a checkout.** Branch tools read objects with `git ls-tree` and `git cat-file`. No working tree is touched and no worktree needs to be mounted to read committed work.

## bridge

| Module | Role |
| --- | --- |
| `app.py` | Builds the Streamable HTTP application, starts one stdio backend per project and forwards calls. |
| `auth.py` | OAuth settings from a profile and the token verifier. |
| `instructions.py` | The text a client receives about the server when it connects. |
| `results.py` | File reads as plain text, the note about partial reads, and tracking of branches that move between reads. |
| `trace.py` | The bounded local record of calls. |

The bridge answers with stateless JSON responses, which work through tunnels that do not support long-lived streams. It keeps one stdio session per project for as long as it runs.

Two behaviours exist because of how clients treat results. File reads are returned as one text block, body first and any note after it, because at least one client shows its model only the last text block of a result. Partial reads end with the exact call that continues them, because models often do not act on `has_more` alone.

## launcher

| Module | Role |
| --- | --- |
| `preflight.py` | Validates the repository, lists and scans the shared files, builds the reduced Git configuration. |
| `profiles.py` | The state directory; `preview` and `prepare`. |
| `container.py` | The `docker run` command for a backend, worktree mounts, and `build`. |
| `ngrok.py` | Runs ngrok for as long as the server runs. |
| `serve.py` | `serve` and `check`. |

`serve` validates every project's OAuth settings first, then runs the preflight for each project, and only then starts containers. A project that fails any step stops the whole command before anything is reachable.

## Configuration

The host reads:

| Variable | Meaning |
| --- | --- |
| `PROJECT_EXPLORER_HOME` | The state directory. Default `~/.project-explorer`. |
| `PROJECT_EXPLORER_IMAGE` | The backend image. Default `project-explorer:dev`. |

The backend reads, set by the launcher or the image:

| Variable | Meaning |
| --- | --- |
| `PROJECT_ROOT` | The repository's working tree. Required. |
| `PROJECT_POLICY_FILE` | The policy file. When unset, only the global rules apply. |
| `PROJECT_WORKTREE_MOUNTS` | JSON pairs of host directory and mount path for linked worktrees. |

The backend can also run without a container, which is how the tests and `demo check` run it:

```sh
PROJECT_ROOT=/path/to/repo uv run python -m project_explorer.core.server
```

This speaks MCP over stdio. It applies the policy when `PROJECT_POLICY_FILE` is set, but none of the container's isolation and none of the launcher's preflight.

## Tests

```sh
uv run python -m unittest discover -s tests
```

The tests use temporary Git repositories and need Git and ripgrep, but not Docker. They cover the access rules, races between a path check and a read, search limits, the Git runner, branches, worktrees, the bridge with fake backends, OAuth verification with a test key, and `serve` over a real loopback port. CI also builds the image and runs the demo checks inside it.

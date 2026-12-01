# Setup

This guide takes one repository from a policy file to an assistant reading it over HTTPS. For a client on the same machine, steps 1 to 3 are enough; continue with [clients/local.md](clients/local.md).

In the commands, `<name>` is the project name from the policy and `/path/to/repo` is the repository. Run them from a checkout of this project with `uv run`, or activate its virtual environment first.

## 1. Install and build the image

```sh
uv sync
uv run project-explorer build
```

`build` creates the image `project-explorer:dev` from this checkout. Run it again after pulling changes. Set `PROJECT_EXPLORER_IMAGE` to use another name.

## 2. Write a policy and preview it

```sh
cp policies/project.example.json policies/<name>.json
uv run project-explorer preview --root /path/to/repo --policy policies/<name>.json
```

List only the directories, extensions and files you want an assistant to read; [policy.md](policy.md) explains every field. `preview` prints each shared file, then a summary: the number of files per allowed directory, listed files that cannot be read, top-level entries with nothing shared, and any secret-like value it found. It writes nothing, so edit and rerun until the list is right.

## 3. Prepare and check

```sh
uv run project-explorer prepare --root /path/to/repo --policy policies/<name>.json
uv run project-explorer check --project <name>
```

`prepare` refuses a project when a shared file contains a secret-like value, is not UTF-8 or is larger than 256,000 bytes; exclude such files in the policy. Otherwise it writes the project's state under the [state directory](#state-directory) and leaves the repository untouched.

`check` starts the backend in its container, calls the six working-tree tools, reads one shared file and confirms that `.env`, `.git` and a path outside the repository are refused. It starts no network service.

`get_git_status` reports changes to shared files only. A clean result does not mean the whole repository is clean.

## 4. Set up sign-in

The server is an OAuth resource server: it verifies access tokens and leaves sign-in and token issuing to an identity provider. The steps below use [Auth0](https://auth0.com); any provider works whose access tokens are RS256 JWTs with `iss`, `aud`, `sub`, `iat`, `exp`, a space-separated `scope` claim, and `azp` or `client_id`.

1. Create an **API** whose identifier is your public MCP URL, including `/mcp` (see step 5). Use RS256 and add the permission `project:read`.
2. Create or pick the **user** who may read the project, and note the user ID. This is the token's `sub` claim. A dashboard administrator is not automatically a user of the tenant.
3. Turn on the [Resource Parameter Compatibility Profile](https://auth0.com/ai/docs/mcp/guides/resource-param-compatibility-profile), so the `resource` parameter that MCP clients send selects this API.
4. Register an OAuth **client** for the assistant, using Authorization Code with PKCE. The client guides give the details: [ChatGPT](clients/chatgpt.md), [Gemini](clients/gemini.md).

The server checks each token's signature against the provider's JWKS, and its issuer, audience, issue time, expiry, `project:read` scope, client ID and `sub`. It never needs a client secret. A secret, if the client uses one, belongs in the assistant's settings only.

## 5. Get an HTTPS URL

The bridge listens on `127.0.0.1` only; a tunnel provides HTTPS. The tunnel does not authenticate anyone. OAuth is what protects the project.

**For a first test**, a Cloudflare Quick Tunnel needs no account:

```sh
cloudflared tunnel --no-autoupdate --protocol http2 \
  --url http://127.0.0.1:8787 \
  --http-host-header 127.0.0.1:8787 \
  --metrics 127.0.0.1:0
```

Its URL changes whenever the tunnel restarts, and the API identifier, the profile and the assistant's settings must then change with it. See its [limits](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).

**For regular use**, a fixed URL is set up once. An ngrok account includes one fixed domain. Run `ngrok config add-authtoken <token>` once; `serve --ngrok` then starts and stops ngrok for you (step 7).

Your public MCP URL is the tunnel's URL followed by `/mcp`.

## 6. Fill in the profile

Edit `config.json` in the project's state directory and set these fields. Leave `root` and `policy_file` as `prepare` wrote them.

```json
{
  "public_url": "https://YOUR-HOST.example/mcp",
  "oauth": {
    "issuer": "https://YOUR-TENANT.us.auth0.com/",
    "jwks_url": "https://YOUR-TENANT.us.auth0.com/.well-known/jwks.json",
    "allowed_subjects": ["YOUR-USER-ID"]
  }
}
```

`issuer` must equal the value in the provider's discovery document exactly, including the trailing slash.

## 7. Serve

```sh
uv run project-explorer serve --project <name>
```

The bridge listens on `127.0.0.1:8787`. If that port is taken, pass `--port 8788` and point the tunnel at the same port. These two ports belong to the OAuth mode: `serve --local` refuses both. Without a complete profile `serve` stops before it starts any backend.

With ngrok, one command runs both:

```sh
uv run project-explorer serve --project <name> --ngrok
```

ngrok starts only after every backend is ready, so the public URL never reaches a server that is still starting. The line `Public MCP URL: …/mcp` means the project is reachable. Ctrl-C stops the server, ngrok and the containers. If ngrok exits on its own, `serve` stops too and prints ngrok's error. `ERR_NGROK_334` means another ngrok agent already uses the URL: stop that one, and do not enable pooling, which would split requests between two servers.

## 8. Connect and verify

Add the public MCP URL to the assistant with OAuth as the authentication method, then check:

1. `curl -i -X POST https://YOUR-HOST.example/mcp` returns `401` with a `WWW-Authenticate` header that points to the resource metadata.
2. Signing in as an allowed user succeeds, and the assistant lists the tools.
3. A question such as "list the project structure and read the first 20 lines of README.md" returns real content.
4. A request for an excluded file is refused.

## Several projects behind one URL

```sh
uv run project-explorer serve --project <name-a> --project <name-b> --ngrok
```

- Each project keeps its own container, policy and trace. The bridge routes a call by its `project` argument.
- All projects must have the same `public_url`, issuer, JWKS URL and `allowed_subjects`; otherwise `serve` stops before starting any backend. One token can read every project being served, so use separate URLs and APIs to give different people different projects.
- With two or more projects every tool takes a required `project` argument and `list_projects` names them. With one project the tools are unchanged.

**Adding a project.** When the existing projects share one URL and OAuth configuration, `prepare` copies both into the new profile. Run `preview`, `prepare` and `check` for the new project, then restart `serve` with one more `--project`.

## What to redo after a change

| You changed | Do this |
| --- | --- |
| A policy | Run `prepare` again, then restart `serve`. |
| The set of served projects | Restart `serve`. |
| This project's code under `core/` | Run `build`, then restart `serve`. |
| Anything else in this project's code | Restart `serve`. |
| Tool names, parameters, descriptions or the instructions, including going from one project to several | Also refresh the connection in the assistant. Some clients keep a copy; see the client guides. |

## State directory

Project state lives in `$PROJECT_EXPLORER_HOME`, by default `~/.project-explorer`.

```
projects/<name>/config.json        the profile: root, policy copy, public URL, OAuth settings (0600)
projects/<name>/policy.json        the policy as last prepared
projects/<name>/manifest.json      the files shared when it was prepared (0600)
projects/<name>/git-config         the reduced Git configuration mounted over .git/config
projects/<name>/trace.jsonl        the call record of the OAuth serve (0600)
projects/<name>/trace-local.jsonl  the call record of serve --local (0600)
demo/                              traces of the HTTP demo
```

`--project <name>` is short for `--profile <state directory>/projects/<name>/config.json`.

The trace records each call's tool name, a fixed set of arguments, sizes, timing and whether it failed. It never records file content, search strings or tokens, and it starts over when it reaches about 1 MB.

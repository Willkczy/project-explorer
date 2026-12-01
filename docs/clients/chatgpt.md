# ChatGPT

ChatGPT on the web can connect to a custom MCP server by URL. Your account or workspace must be allowed to add one; see OpenAI's [custom MCP guide](https://developers.openai.com/api/docs/guides/custom-mcp-server).

## Try the demo first

```sh
uv run project-explorer build
uv run project-explorer demo share
```

This serves a synthetic repository over a temporary Cloudflare Quick Tunnel and prints a `Public MCP URL`. Add it in ChatGPT as a custom MCP server with **No authentication** and ask:

> Use Project Explorer: list the project structure, show the Git status, read src/app.py and its unstaged diff, then the staged diff of README.md. Explain both changes and quote line numbers.

The demo has no OAuth, so anyone with the URL can call it. It serves only data it generated, and stopping the command removes both the URL and the data. `cloudflared` must be installed.

## Connect a real project

Complete [setup.md](../setup.md) first. Then:

1. In your identity provider, register an OAuth client for ChatGPT that uses Authorization Code with PKCE (S256). With Auth0 this is either a pre-registered application or [Client ID Metadata Documents](https://auth0.com/docs/get-started/auth0-overview/create-applications/register-applications-with-cimd); with the latter, also grant the third-party client access to the API and enable a login connection for it. OpenAI's [authentication guide](https://developers.openai.com/plugins/build/auth) lists what ChatGPT expects.
2. In ChatGPT, add a custom MCP server. Use your public MCP URL, ending in `/mcp`, as the server URL and choose **OAuth**.
3. Sign in as a user listed in `allowed_subjects`.
4. In a new conversation, select the server and ask it to list the project structure.

Never add a real project with "No authentication", and never reuse the demo's URL for one.

## Behaviour worth knowing

Observed with ChatGPT on the web in November 2026. Clients change; treat these as a starting point.

- **Instructions and the tool list are cached.** ChatGPT fetched them when the connection was created or refreshed, not when `serve` restarted. After a change to tool descriptions, parameters or the number of served projects, refresh the connection in ChatGPT, or the model keeps the old version.
- **Calls come from OpenAI's servers**, so a tunnel's interstitial page for browsers does not affect them.
- **Failure reasons are read.** Given `Path is not a directory`, the model retried with the directory within seconds.
- **Reads can stop early.** The model sometimes stopped before the end of a file although `has_more` was true. Ask for the whole file when completeness matters, and ask which line ranges were read.
- **Branch names are reused.** When continuing a read the model tended to pass the branch name rather than the commit. If the branch moves in between, the result's note says so.
- **`owner/name` reads as a repository.** A prompt that names a branch like `alice/feature` without the word "branch" was treated as a repository name, and the model read a different branch without saying so. Write "the branch `alice/feature`".
- **Quoted code may be reformatted.** Short quotes were sometimes re-wrapped. Ask for exact lines when wording matters.

## Useful prompts

- "Which branches are ahead of the checked-out one? Summarise what each changed."
- "Read the whole of `src/server.py` on the branch `agent/feature`, and tell me which commit you read."
- "Compare the branch `agent/feature` with HEAD. List every changed file, including any you could not read."
- "What has the worktree on branch `agent/feature` changed that is not committed yet?"

# A client on the same machine

A program on the same machine, such as Claude Code or another MCP client, can connect to `http://127.0.0.1:<port>/mcp` directly. No tunnel and no OAuth are involved, so the profile's `public_url` and OAuth fields can stay empty.

Complete steps 1 to 3 of [setup.md](../setup.md), then:

```sh
uv run project-explorer serve --local --project <name> --port 8791
```

```text
Serving: <name>
Local MCP URL (no authentication): http://127.0.0.1:8791/mcp
Trace: /home/you/.project-explorer/projects/<name>/trace-local.jsonl
WARNING: port 8791 has no authentication; anything that reaches it can read these projects. Never point ngrok, cloudflared or any other tunnel at it.
```

Point the client at that URL. In an MCP configuration file:

```json
{
  "mcpServers": {
    "project-explorer": { "type": "http", "url": "http://127.0.0.1:8791/mcp" }
  }
}
```

## Rules of this mode

**The port has no authentication. Anything that can reach it can read the project.**

- `--port` is required and may not be 8787 or 8788. The setup guide gives those two to the OAuth mode and its tunnel, and a tunnel left running must never end up pointing here.
- `--local` cannot be combined with `--ngrok`.
- The bridge accepts `Host: 127.0.0.1:<port>` and `localhost:<port>` only, and rejects every request with an `Origin` header, which a web page would send. A tunnel that rewrites `Host` is indistinguishable from a local caller, so these checks do not make it safe to expose the port.
- Other programs and other users on the machine can connect.

Everything else is the same as the OAuth mode: the container, the policy, the reduced Git configuration, the preflight scan, the tools and the instructions. Repeat `--project` to serve several projects; they do not need matching OAuth settings here.

Calls are recorded in `trace-local.jsonl`, apart from the OAuth mode's `trace.jsonl`. Both modes can run at the same time on different ports, each with its own containers.

## Without the bridge

A client that starts MCP servers itself can run the backend over stdio:

```sh
PROJECT_ROOT=/path/to/repo PROJECT_POLICY_FILE=/path/to/policy.json \
  uv run python -m project_explorer.core.server
```

This applies the policy and the global rules but not the container, the reduced Git configuration or the preflight scan. Results are JSON objects; the plain-text file bodies and continuation notes are added by the bridge.

## Not verified

- Reading a private repository from Claude Code through this mode. It was tested with the synthetic repository only.
- Whether Claude Code shows its model the text content of a result or only `structuredContent`. Continuation notes, branch-moved warnings and truncation notes are in the text content.

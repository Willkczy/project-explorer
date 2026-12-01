"""Serve prepared projects over HTTP, and check one locally without any network service."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ..bridge.app import ProjectBackend, create_app
from ..bridge.auth import OAuthConfig, OwnerTokenVerifier
from ..bridge.results import decode_result
from ..bridge.trace import TraceRecorder
from ..checks import require
from ..core.tools import TOOL_NAMES
from .container import load_backend
from .ngrok import NgrokTunnel
from .preflight import regular_bytes
from .profiles import connection_key

DEFAULT_PORT = 8787
# The OAuth serve listens on these, and the documented cloudflared and ngrok commands point
# at them; the unauthenticated local mode never does.
TUNNEL_PORTS = (8787, 8788)
LOCAL_WITH_NGROK = "--local serves without OAuth, so it cannot run with --ngrok"
# Its own file: the OAuth serve may write trace.jsonl at the same time, and two writers
# would each truncate at their own offset.
LOCAL_TRACE = "trace-local.jsonl"


async def first_file_with_text(read, files):
    """(path, result) of the first exposed file that returns text, README.md first; None when none does.

    read(path) returns (failed, data) like decode_result. An empty file fails
    read_project_file, so it cannot show that a file body comes through.
    """
    for path in sorted(files, key=lambda path: path != "README.md"):
        failed, data = await read(path)
        if not failed and data.get("content"):
            return path, data
    return None


async def check(profile_path):
    root, config, (command, env) = load_backend(profile_path)
    parameters = StdioServerParameters(command=command[0], args=command[1:], env=env)
    with tempfile.TemporaryFile(mode="w+") as errors:
        async with stdio_client(parameters, errlog=errors) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                require({tool.name for tool in (await session.list_tools()).tools} == TOOL_NAMES, "Unexpected tools")

                async def call(name, arguments):
                    failed, data = decode_result(await session.call_tool(name, arguments))
                    require(not failed, f"Local project tool failed: {name}")
                    print(f"PASS local {name}", flush=True)
                    return data

                await call("list_directory", {})
                tree = await call("get_project_tree", {"max_depth": 3})
                # Not every project exposes a README, and a README can be empty; any exposed
                # file with text shows the body comes through.
                files = [
                    entry["path"]
                    for entry in tree["entries"]
                    if entry["type"] == "file" and entry.get("readable", True)
                ]
                require(bool(files), "No exposed file in the project tree")
                await call("search_project", {"query": "import"})

                async def read(path):
                    return decode_result(
                        await session.call_tool("read_project_file", {"path": path, "start_line": 1, "end_line": 20})
                    )

                found = await first_file_with_text(read, files)
                require(found is not None, "No exposed file in the project tree returned any text")
                sample = found[0]
                print(f"PASS local read_project_file ({sample})", flush=True)
                await call("get_git_status", {})
                await call("get_git_diff", {"path": sample})
                for path in (".env", ".git/config", "../outside.py"):
                    failed, _ = decode_result(await session.call_tool("read_project_file", {"path": path}))
                    require(failed, f"Access should be denied: {path}")
                print("PASS .env, .git and path traversal are denied", flush=True)
    print(f"Local verification complete for {config['name']}; no public endpoint was created.")


def open_trace(path):
    require(not path.is_symlink(), "Trace must not be a symlink")
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        trace = os.fdopen(descriptor, "a+", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise
    trace.seek(0, 2)
    return trace


def serve(profile_paths, port, ngrok=False, local=False):
    """Serve one or more projects behind one URL; they must share its OAuth settings.

    With ngrok, also run `ngrok http` for public_url while serving. With local, serve
    them without OAuth to a client on this machine instead, such as claude started
    with --mcp-config; public_url and the OAuth settings are not read.
    """
    require(not (local and ngrok), LOCAL_WITH_NGROK)
    if local:
        require(0 < port < 65536, "--local needs a port from 1 to 65535")
        require(
            port not in TUNNEL_PORTS,
            f"--local cannot use port {port}: the OAuth serve and the documented tunnel commands "
            "use 8787 and 8788; choose another --port",
        )
    paths = [Path(path).resolve(strict=True) for path in profile_paths]
    require(bool(paths), "Provide at least one project")
    require(len(set(paths)) == len(paths), "Each profile can be served only once")
    oauth = None
    if not local:
        # Validate authentication for every project before mounting/starting any private-data backend.
        connections = [OAuthConfig.from_profile(json.loads(regular_bytes(path, 64_000))) for path in paths]
        oauth = connections[0]
        for path, other in zip(paths[1:], connections[1:], strict=True):
            require(
                connection_key(other) == connection_key(oauth),
                f"{path.parent.name} uses another public_url or OAuth settings than {paths[0].parent.name}; "
                "projects served together must share them",
            )
    executable = shutil.which("ngrok") if ngrok else None
    require(not ngrok or executable is not None, "ngrok is not installed; install it or start serve without --ngrok")
    loaded = [load_backend(path) for path in paths]
    names = [config["name"] for _, config, _ in loaded]
    require(len(set(names)) == len(names), "Two profiles serve the same project name")
    traces = [path.parent / (LOCAL_TRACE if local else "trace.jsonl") for path in paths]
    with ExitStack() as stack:
        projects = [
            ProjectBackend(config["name"], backend, TraceRecorder(stack.enter_context(open_trace(trace))))
            for trace, (_, config, backend) in zip(traces, loaded, strict=True)
        ]
        access = (
            {"unauthenticated_local": True}
            if local
            else {"auth": oauth.settings(), "token_verifier": OwnerTokenVerifier(oauth)}
        )
        app = create_app(
            synthetic=False,
            name=f"project-explorer-{names[0]}" if len(names) == 1 else "project-explorer",
            projects=projects,
            **access,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", access_log=False, limit_concurrency=16
            )
        )
        tunnel = stack.enter_context(NgrokTunnel(oauth.public_url, port, server, executable)) if ngrok else None
        print(f"Serving: {', '.join(names)}")
        if local:
            print(f"Local MCP URL (no authentication): http://127.0.0.1:{port}/mcp")
            for trace in traces:
                print(f"Trace: {trace}")
            print(
                f"WARNING: port {port} has no authentication; anything that reaches it can read these projects. "
                "Never point ngrok, cloudflared or any other tunnel at it.",
                flush=True,
            )
        else:
            print(f"Protected MCP origin: http://127.0.0.1:{port}/mcp")
            print(f"Canonical OAuth resource: {oauth.public_url}")
        if tunnel is not None:
            print("ngrok starts once the server is ready; Ctrl-C stops both.", flush=True)
        server.run()
        if tunnel is not None and tunnel.failure is not None:
            raise RuntimeError(f"ngrok stopped, so the server stopped too:\n{tunnel.failure}")

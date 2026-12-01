"""Serve the synthetic repository through the HTTP bridge: check it locally or share it for a while."""

from __future__ import annotations

import asyncio
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import httpx2 as httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ..bridge.app import create_app
from ..bridge.results import decode_result
from ..bridge.trace import TraceRecorder
from ..checks import require
from ..core.tools import TOOL_NAMES
from ..launcher.container import server_command
from ..launcher.profiles import ensure_home
from .workspace import seed_workspace


def listener(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


async def verify_url(url: str) -> None:
    """Verify the actual HTTP protocol and backend data before connecting a client."""
    async with streamable_http_client(url) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            require({tool.name for tool in tools} == TOOL_NAMES, "HTTP tool manifest mismatch")
            require(
                all(tool.annotations and tool.annotations.read_only_hint is True for tool in tools),
                "Missing read-only annotations",
            )
            print(f"PASS HTTP MCP handshake; {len(TOOL_NAMES)} read-only tools listed", flush=True)
            calls = [
                ("list_directory", {}),
                ("get_project_tree", {"max_depth": 2}),
                ("search_project", {"query": "demo_needle"}),
                ("read_project_file", {"path": "src/app.py"}),
                ("get_git_status", {}),
                ("get_git_diff", {"path": "src/app.py"}),
            ]
            results = {}
            for name, arguments in calls:
                raw_result = await session.call_tool(name, arguments)
                failed, data = decode_result(raw_result)
                require(not failed, f"HTTP tool failed: {name}")
                if name == "read_project_file":
                    require(raw_result.structured_content == data, "File-read structured content missing")
                    require(raw_result.content[0].text == data["content"], "File text must be directly readable")
                results[name] = data
                print(f"PASS HTTP {name}", flush=True)
            require(
                any(entry["path"] == "src/app.py" for entry in results["get_project_tree"]["entries"]),
                "Source missing from tree",
            )
            require(results["search_project"]["matches"], "Expected demo search match")
            require("demo_needle" in results["read_project_file"]["content"], "Latest source content missing")
            require("demo_needle" in results["get_git_diff"]["diff"], "Unstaged diff missing")
            failed, note = decode_result(await session.call_tool("read_project_file", {"path": "notes.txt"}))
            require(not failed and note["content"] == "1: Untracked demo notes.", "Untracked file body missing")
            for path in (".env", "../outside.py"):
                failed, _ = decode_result(await session.call_tool("read_project_file", {"path": path}))
                require(failed, f"HTTP access should be denied: {path}")
            print("PASS HTTP results match the synthetic repository; sensitive paths are denied", flush=True)


async def run_server(mode: str, port: int) -> None:
    """Start the bridge on a fresh synthetic repository, then check it ("check") or publish it ("share")."""
    artifacts = ensure_home() / "demo"
    require(not artifacts.is_symlink(), "Demo state must not be a symlink")
    artifacts.mkdir(mode=0o700, exist_ok=True)
    with (
        tempfile.NamedTemporaryFile(
            mode="w+", encoding="utf-8", prefix="web-trace-", suffix=".jsonl", dir=artifacts, delete=False
        ) as trace_file,
        tempfile.TemporaryDirectory(prefix="project-explorer-web-") as temporary,
        listener(port) as sock,
    ):
        workspace = Path(temporary).resolve() / "workspace"
        seed_workspace(workspace)
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(TraceRecorder(trace_file), backend=server_command(workspace, docker=True)),
                log_level="warning",
                access_log=False,
                limit_concurrency=16,
                timeout_keep_alive=5,
            )
        )
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(600):
                if server.started:
                    break
                if running.done():
                    await running
                    raise RuntimeError("HTTP bridge failed to start")
                await asyncio.sleep(0.05)
            require(server.started, "HTTP bridge startup timed out")
            if mode == "check":
                await asyncio.wait_for(verify_url(address + "/mcp"), timeout=30)
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post(address + "/mcp", headers={"Host": "untrusted.invalid"}, json={})
                    require(response.status_code == 421, "Untrusted Host was not rejected")
                print("PASS HTTP untrusted Host header is rejected; nothing was made public", flush=True)
            else:
                print(f"Synthetic repository for this run: {workspace}", flush=True)
                print(f"Local trace: {trace_file.name}", flush=True)
                await quick_tunnel(address, running)
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(running, timeout=10)
            except TimeoutError:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)


async def quick_tunnel(address: str, server_task: asyncio.Task) -> None:
    """Publish only this synthetic demo over a temporary HTTPS URL."""
    binary = shutil.which("cloudflared")
    require(binary is not None, "cloudflared is not installed; install it to share the demo over a Quick Tunnel")
    print(
        "Public demo: synthetic repository only. It has no OAuth, so anyone with the URL can call the tools.",
        flush=True,
    )
    process = await asyncio.create_subprocess_exec(
        binary,
        "tunnel",
        "--no-autoupdate",
        "--protocol",
        "http2",
        "--url",
        address,
        "--http-host-header",
        address.removeprefix("http://"),
        "--metrics",
        "127.0.0.1:0",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    announced = False
    try:
        while True:
            reading = asyncio.create_task(process.stderr.readline())
            done, _ = await asyncio.wait((reading, server_task), return_when=asyncio.FIRST_COMPLETED)
            if server_task in done:
                reading.cancel()
                await asyncio.gather(reading, return_exceptions=True)
                await server_task
                return
            line = await reading
            if not line:
                raise RuntimeError(f"HTTPS tunnel stopped (exit {await process.wait()})")
            text = line.decode("utf-8", errors="replace")
            match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", text)
            if match and not announced:
                url = match.group(0) + "/mcp"
                print(f"Public MCP URL: {url}", flush=True)
                print("In the MCP client, use this URL as the server URL and choose no authentication.", flush=True)
                print(
                    "Keep this process running; Ctrl-C stops the HTTP bridge and the temporary HTTPS URL.", flush=True
                )
                announced = True
            elif "ERR" in text:
                print(text.rstrip(), file=sys.stderr, flush=True)
            require(not server_task.done(), "HTTP bridge stopped")
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()


def check(url: str | None = None) -> None:
    """Check the tools over HTTP: against url when given, else a bridge started for this check."""
    if url:
        asyncio.run(asyncio.wait_for(verify_url(url), timeout=45))
    else:
        asyncio.run(run_server("check", 0))


def share(port: int = 0) -> None:
    """Serve the synthetic repository over a Cloudflare Quick Tunnel until interrupted."""
    asyncio.run(run_server("share", port))

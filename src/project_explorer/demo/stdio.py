"""Exercise the real MCP protocol over stdio against the synthetic repository."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ..bridge.results import decode_result
from ..checks import require
from ..core.tools import TOOL_NAMES
from ..launcher.container import server_command
from .workspace import seed_workspace


async def check_workspace(workspace: Path, docker: bool) -> None:
    command, env = server_command(workspace, docker)
    params = StdioServerParameters(command=command[0], args=command[1:], env=env)
    # Expected access denials are logged by the SDK; show logs only on failure.
    with tempfile.TemporaryFile(mode="w+") as errors:
        try:
            async with stdio_client(params, errlog=errors) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    require({tool.name for tool in tools} == TOOL_NAMES, "Unexpected MCP tools")
                    for tool in tools:
                        annotations = tool.annotations.model_dump(by_alias=True) if tool.annotations else {}
                        require(annotations.get("readOnlyHint") is True, f"Missing readOnlyHint: {tool.name}")
                    print(f"PASS MCP handshake; {len(TOOL_NAMES)} read-only tools registered", flush=True)

                    async def call(name: str, arguments: dict | None = None) -> dict:
                        failed, data = decode_result(await session.call_tool(name, arguments or {}))
                        require(not failed, f"{name} failed: {data}")
                        return data

                    listing = await call("list_directory")
                    require(
                        {entry["name"] for entry in listing["entries"]} == {"src", "README.md", "notes.txt"},
                        "Directory filtering failed",
                    )
                    print("PASS list_directory: sensitive files and .git are filtered out", flush=True)
                    tree = await call("get_project_tree", {"max_depth": 2})
                    require(any(entry["path"] == "src/app.py" for entry in tree["entries"]), "Nested source missing")
                    print("PASS get_project_tree: found src/app.py", flush=True)
                    search = await call("search_project", {"query": "DeMo_NeEdLe"})
                    require(
                        search["matches"]
                        == [{"path": "src/app.py", "line": 2, "content": 'return "hello demo_needle"'}],
                        "Search behavior changed",
                    )
                    print("PASS search_project: case-insensitive match on line 2", flush=True)
                    read = await call("read_project_file", {"path": "src/app.py", "end_line": 5})
                    require('2:     return "hello demo_needle"' in read["content"], "Numbered file read failed")
                    print("PASS read_project_file: read the uncommitted working-tree content", flush=True)
                    status = await call("get_git_status")
                    states = {entry["path"]: entry for entry in status["entries"]}
                    require(states["README.md"]["staged"], "Missing staged change")
                    require(states["src/app.py"]["unstaged"], "Missing unstaged change")
                    require(states["notes.txt"]["untracked"], "Missing untracked file")
                    print("PASS get_git_status: staged, unstaged and untracked changes told apart", flush=True)
                    diff = await call("get_git_diff", {"path": "src/app.py"})
                    require('+    return "hello demo_needle"' in diff["diff"], "Unstaged diff missing")
                    staged = await call("get_git_diff", {"path": "README.md", "staged": True})
                    require("+Staged documentation change." in staged["diff"], "Staged diff missing")
                    print("PASS get_git_diff: unstaged and staged diffs", flush=True)
                    for path in (".env", "../outside.py"):
                        failed, _ = decode_result(await session.call_tool("read_project_file", {"path": path}))
                        require(failed, f"Access should be denied: {path}")
                    print("PASS .env and path traversal are denied", flush=True)
        except BaseException:
            errors.seek(0)
            print(errors.read()[-6000:], file=sys.stderr)
            raise


def run(docker: bool) -> None:
    """Seed a synthetic repository, check every tool against it over stdio, and remove it."""
    require(shutil.which("git") is not None, "Git is required")
    with tempfile.TemporaryDirectory(prefix="project-explorer-demo-") as tmp:
        workspace = Path(tmp).resolve() / "workspace"
        seed_workspace(workspace)
        asyncio.run(asyncio.wait_for(check_workspace(workspace, docker), timeout=45))
    print("Demo complete; the synthetic repository was removed.")

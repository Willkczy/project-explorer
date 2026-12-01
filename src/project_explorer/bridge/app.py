"""Streamable HTTP in front of stdio backends: a fixed set of read-only tools, one backend per project."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import sys
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from starlette.responses import JSONResponse

from ..checks import require
from ..core.tools import READ_ONLY, TOOL_NAMES, TOOLS
from .instructions import instructions
from .results import FILE_READ_TOOLS, RefVersions, render_file_read
from .trace import TraceRecorder


@dataclass(eq=False)
class ProjectBackend:
    """One policy-bound backend with its own trace, concurrency limit and branch tracking."""

    name: str | None
    launch: tuple[list[str], dict[str, str]]
    trace: TraceRecorder | None = None
    session: ClientSession | None = field(default=None, init=False)
    limiter: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4), init=False)
    # Branch names such as main repeat across projects, so each project tracks its own.
    ref_versions: RefVersions = field(default_factory=RefVersions, init=False)


ProjectName = Annotated[str, Field(description="The project to read: one name from list_projects.")]
# The project chosen by the tool call in progress, when several are served.
_selected_project: contextvars.ContextVar[ProjectBackend | None] = contextvars.ContextVar(
    "selected_project", default=None
)


def forwarding_tool(fn, forward):
    """A tool with fn's name, parameters and description that sends the call to a backend.

    An optional argument that was left out is not forwarded, so the backend applies
    its own default; every other argument is forwarded, defaults included.
    """
    signature = inspect.signature(fn, eval_str=True)

    async def tool(**arguments) -> CallToolResult:
        bound = signature.bind(**arguments)
        bound.apply_defaults()
        return await forward(fn.__name__, {key: value for key, value in bound.arguments.items() if value is not None})

    # The SDK builds the input schema from the signature and type hints, and the description from the docstring.
    tool.__name__ = fn.__name__
    tool.__doc__ = inspect.getdoc(fn)
    tool.__signature__ = signature.replace(return_annotation=CallToolResult)
    tool.__annotations__ = {parameter.name: parameter.annotation for parameter in signature.parameters.values()}
    tool.__annotations__["return"] = CallToolResult
    return tool


def with_project(fn, by_name):
    """Add a required project argument that picks the backend for this call."""
    signature = inspect.signature(fn, eval_str=True)
    parameters = [
        inspect.Parameter("project", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=ProjectName),
        *signature.parameters.values(),
    ]

    @functools.wraps(fn)
    async def tool(project, **arguments):
        target = by_name.get(project)
        if target is None:
            raise ToolError(f"Unknown project; available projects: {', '.join(by_name)}")
        selected = _selected_project.set(target)
        try:
            return await fn(**arguments)
        finally:
            _selected_project.reset(selected)

    tool.__signature__ = signature.replace(parameters=parameters)
    tool.__annotations__ = {parameter.name: parameter.annotation for parameter in parameters}
    tool.__annotations__["return"] = signature.return_annotation
    return tool


@asynccontextmanager
async def start_backend(project: ProjectBackend, label: str):
    """Run one backend for as long as the server runs; refuse it if its tools are not the expected set."""
    command, env = project.launch
    parameters = StdioServerParameters(command=command[0], args=command[1:], env=env)
    with tempfile.TemporaryFile(mode="w+") as errors:
        try:
            async with stdio_client(parameters, errlog=errors) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    require({tool.name for tool in tools} == TOOL_NAMES, "Backend tool manifest changed")
                    project.session = session
                    try:
                        yield
                    finally:
                        project.session = None
        except BaseException:
            errors.seek(0)
            print(label + errors.read()[-4000:], file=sys.stderr)
            raise


def create_app(
    trace: TraceRecorder | None = None,
    *,
    synthetic=True,
    name="project-explorer-demo",
    auth=None,
    token_verifier=None,
    backend=None,
    projects: list[ProjectBackend] | None = None,
    unauthenticated_local=False,
):
    """Expose a fixed set of read-only tools; real project mode requires OAuth and a fixed backend.

    backend is the (command, environment) that starts one stdio backend; projects
    serves several policy-bound backends behind one URL. With more than one,
    every tool takes a required project argument and list_projects names them; with
    one, the tools are the same as with backend.

    unauthenticated_local=True is the only way to serve a real project without OAuth:
    for a client on this machine, such as claude started with --mcp-config. It accepts
    loopback Host headers only and no Origin header; a tunnel that rewrites Host still
    gets past that, so nothing public may forward to it.
    """
    if unauthenticated_local:
        require(not synthetic, "unauthenticated_local applies only to a real project")
        require(auth is None and token_verifier is None, "unauthenticated_local serves without OAuth; pass no auth")
        require(backend is not None or bool(projects), "A real project requires a policy-bound backend")
    elif not synthetic:
        require(
            auth is not None and token_verifier is not None and (backend is not None or bool(projects)),
            "A real project requires OAuth and a policy-bound backend",
        )
    if projects is None:
        require(backend is not None, "Give one backend or a list of projects")
        projects = [ProjectBackend(None, backend, trace)]
    else:
        require(bool(projects) and backend is None and trace is None, "Give either one backend or a list of projects")
    multi = len(projects) > 1
    by_name = {project.name: project for project in projects}
    if multi:
        require(
            len(by_name) == len(projects) and all(isinstance(key, str) and key for key in by_name),
            "Each served project needs its own name",
        )
    mcp = MCPServer(
        name,
        log_level="WARNING",
        auth=auth,
        token_verifier=token_verifier,
        instructions=instructions(synthetic=synthetic, several=multi),
    )

    async def forward(name, arguments):
        project = _selected_project.get() if multi else projects[0]
        require(project is not None and project.session is not None, "Backend is not ready")
        started = time.monotonic()
        result = None
        moved_from = None
        try:
            async with project.limiter:
                response = await asyncio.wait_for(project.session.call_tool(name, arguments), timeout=10)
            require(isinstance(response, CallToolResult), "Unexpected backend result")
            moved_from = project.ref_versions.observe(name, arguments, response)
            if name in FILE_READ_TOOLS:
                result = render_file_read(name, response, moved_from, project.name if multi else None)
            else:
                result = response
            return result
        finally:
            if project.trace is not None:
                try:
                    project.trace.record(
                        name, arguments, result, time.monotonic() - started, ref_moved=moved_from is not None
                    )
                except (OSError, ValueError):
                    # Diagnostics must not turn a successful tool call into a failure.
                    print("MCP trace could not be written", file=sys.stderr)

    if multi:

        @mcp.tool(annotations=READ_ONLY)
        async def list_projects() -> CallToolResult:
            """List the projects this server can read. Pass one name as project to every other tool."""
            data = {"projects": [{"name": project.name} for project in projects]}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))], structured_content=data)

    for fn in TOOLS:
        tool = forwarding_tool(fn, forward)
        mcp.add_tool(with_project(tool, by_name) if multi else tool, annotations=READ_ONLY)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(_request):
        # Unauthenticated: report readiness only, never project names.
        ready = all(project.session is not None for project in projects)
        return JSONResponse({"ready": ready, "synthetic_demo": synthetic}, status_code=200 if ready else 503)

    # Stateless JSON responses work without a long-lived SSE connection.
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=64_000,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*"]
            + ([urlsplit(str(auth.resource_server_url)).netloc] if auth is not None else []),
            # The local mode's client is a program, which sends no Origin. Any Origin means a web
            # page, even one on a local dev server: it can open a GET stream that holds a connection.
            allowed_origins=[]
            if unauthenticated_local
            else ["https://chatgpt.com", "http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with AsyncExitStack() as stack:
            for project in projects:
                await stack.enter_async_context(start_backend(project, f"[{project.name}] " if multi else ""))
            async with original_lifespan(application) as state:
                yield state

    app.router.lifespan_context = lifespan
    return app

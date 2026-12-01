"""The stdio MCP server that runs in the container."""

from __future__ import annotations

import inspect

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from . import settings
from .secret_scan import find_secret
from .tools import READ_ONLY, TOOLS

MAX_ERROR_CHARS = 200


def _model_message(error: BaseException | None) -> str | None:
    """The text of an error the project raised on purpose, or None to keep it hidden.

    Project code raises ValueError, PermissionError and TimeoutError with fixed
    messages written for the model, such as "Ref not found; call list_git_refs
    for usable names". The operating system raises the same OSError types with
    an errno and often an absolute path, and UnicodeError quotes input bytes, so
    those, like every other exception, keep the SDK's generic message.
    """
    if isinstance(error, UnicodeError):
        return None
    if isinstance(error, OSError):
        if not isinstance(error, (PermissionError, TimeoutError)):
            return None
        if error.errno is not None or error.filename is not None:
            return None
    elif not isinstance(error, ValueError):
        return None
    message = str(error)
    if not message or len(message) > MAX_ERROR_CHARS or find_secret(message):
        return None
    return message


class ProjectServer(MCPServer):
    """MCPServer that shows the model why a call failed.

    The SDK hides the text of any exception other than ToolError, so without
    this every failure reads only "Error executing tool <name>" and the model
    cannot tell a missing branch from a bad line range.
    """

    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as error:
            message = _model_message(error.__cause__)
            if message is None:
                raise
            raise ToolError(f"Error executing tool {name}: {message}") from error.__cause__


mcp = ProjectServer("project-explorer")
for tool in TOOLS:
    mcp.add_tool(tool, description=inspect.getdoc(tool), annotations=READ_ONLY)


def main() -> None:
    # A missing root or an unreadable policy must stop the server here, before it serves anything.
    settings.load()
    mcp.run()


if __name__ == "__main__":
    main()

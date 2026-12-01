"""A bounded local record of tool calls, without file bodies or search strings."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from mcp.types import TextContent

from .results import FILE_READ_TOOLS, decode_result


class TraceRecorder:
    """Keep bounded local diagnostics without storing file bodies or queries."""

    MAX_BYTES = 1_000_000

    def __init__(self, output):
        self.output = output

    def record(self, name, arguments, result, elapsed, *, ref_moved=False):
        public_arguments = {
            key: arguments[key]
            for key in (
                "path",
                "start_line",
                "end_line",
                "staged",
                "max_depth",
                "ref",
                "worktree",
                "base",
                "head",
                "limit",
                "case_sensitive",
                "whole_word",
                "context_lines",
            )
            if key in arguments
        }
        if "query" in arguments:
            public_arguments["query_chars"] = len(arguments["query"])
        event = {
            "time": datetime.now(UTC).isoformat(),
            "tool": name,
            "arguments": public_arguments,
            "elapsed_ms": round(elapsed * 1000),
        }
        if ref_moved:
            event["ref_moved"] = True
        if result is None:
            event["transport_error"] = True
        else:
            event["is_error"] = result.is_error
            event["text_chars"] = sum(len(item.text) for item in result.content if isinstance(item, TextContent))
            event["has_structured_content"] = result.structured_content is not None
            if name in FILE_READ_TOOLS and not result.is_error:
                failed, data = decode_result(result)
                if not failed and isinstance(data.get("content"), str):
                    event["file_content_chars"] = len(data["content"])
                    event["returned_start_line"] = data.get("start_line")
                    event["returned_end_line"] = data.get("end_line")
                    event["total_lines"] = data.get("total_lines")
                    event["has_more"] = data.get("has_more")
                    event["truncated"] = data.get("truncated")
        record = json.dumps(event, ensure_ascii=True) + "\n"
        if self.output.tell() + len(record) > self.MAX_BYTES:
            self.output.seek(0)
            self.output.truncate()
        self.output.write(record)
        self.output.flush()

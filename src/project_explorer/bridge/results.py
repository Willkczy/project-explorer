"""What the bridge does with a backend result before a model reads it."""

from __future__ import annotations

import json
import time
from collections import OrderedDict

from mcp.types import CallToolResult, TextContent

from ..checks import require
from ..core.read import MAX_LINE_CHARS, MAX_LINES, MAX_OUTPUT_CHARS

FILE_READ_TOOLS = {"read_project_file", "read_file_at_ref"}


def decode_result(result) -> tuple[bool, dict]:
    payload = result.model_dump(mode="json", by_alias=True)
    if payload.get("isError"):
        return True, payload
    structured = payload.get("structuredContent")
    if structured is not None:
        return False, structured
    texts = [item["text"] for item in payload.get("content", []) if item["type"] == "text"]
    require(len(texts) == 1, "Expected one JSON tool result")
    return False, json.loads(texts[0])


class RefVersions:
    """Remember which commit each ref name last resolved to in a file read.

    Models often continue a read_file_at_ref with the branch name instead of
    the returned commit, so a branch that moves between two reads would mix
    versions without anyone noticing. A full SHA always reads one version and
    is not tracked.
    """

    MAX_REFS = 64

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.seen = OrderedDict()

    def observe(self, name: str, arguments: dict, result: CallToolResult) -> tuple[str, float] | None:
        """Record this read's commit; return (previous commit, seconds since) if the ref moved."""
        ref = arguments.get("ref")
        if name != "read_file_at_ref" or not isinstance(ref, str) or result.is_error:
            return None
        failed, data = decode_result(result)
        commit = data.get("commit")
        if failed or not isinstance(commit, str) or ref == commit:
            return None
        now = self.clock()
        previous = self.seen.pop(ref, None)
        self.seen[ref] = (commit, now)
        while len(self.seen) > self.MAX_REFS:
            self.seen.popitem(last=False)
        if previous is None or previous[0] == commit:
            return None
        return previous[0], now - previous[1]


def _ago(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute ago"
    if minutes < 120:
        return f"{minutes} minute{'' if minutes == 1 else 's'} ago"
    return f"{round(minutes / 60)} hours ago"


def read_note(
    name: str, data: dict, moved_from: tuple[str, float] | None = None, project: str | None = None
) -> str | None:
    """Say in plain text what a read left out, for models that ignore structuredContent.

    With several projects served, project names the one to continue in.
    """
    has_more, truncated = data.get("has_more") is True, data.get("truncated") is True
    if not (has_more or truncated or moved_from):
        return None
    sentences = []
    if moved_from:
        previous, age = moved_from
        sentences.append(
            f"{data['ref']} now points to commit {data['commit']}, but a read through {data['ref']} "
            f"{_ago(age)} returned commit {previous}; text read before this call may come from the "
            f"older version. Pass ref={data['commit']} to keep one version, and re-read earlier "
            "parts you rely on."
        )
    end, total = data["end_line"], data["total_lines"]
    if has_more:
        remaining = total - end
        sentences.append(
            f"Showing lines {data['start_line']}-{end} of {total}; "
            f"{remaining} more line{'' if remaining == 1 else 's'} not shown."
        )
    if truncated:
        # render_line_range sets truncated when it cuts a line to MAX_LINE_CHARS or stops at
        # MAX_OUTPUT_CHARS. Only a cut line has more than MAX_LINE_CHARS after its "N: " prefix.
        cut = []
        for line in data["content"].split("\n"):
            number, _, text = line.partition(": ")
            if len(text) > MAX_LINE_CHARS:
                cut.append(number)
        if cut:
            subject = f"Line {cut[0]} is" if len(cut) == 1 else f"Lines {', '.join(cut)} are"
            sentences.append(
                f"{subject} longer than {MAX_LINE_CHARS:,} characters and cut at that length "
                "(marked [line truncated]); reading again does not return the rest."
            )
        else:
            sentences.append(f"This read stopped at the {MAX_OUTPUT_CHARS:,}-character limit.")
    if has_more:
        call = [name]
        if project is not None:
            call.append(f"project={json.dumps(project)}")
        if name == "read_file_at_ref":
            # The resolved commit keeps every part of a ref read on the same version.
            call.append(f"ref={data['commit']}")
        elif isinstance(data.get("worktree"), str):
            call.append(f"worktree={json.dumps(data['worktree'], ensure_ascii=False)}")
        # An explicit end_line also works with backends whose end_line default is fixed at 400.
        call += [
            f"path={json.dumps(data['path'], ensure_ascii=False)}",
            f"start_line={end + 1}",
            f"end_line={min(end + MAX_LINES, total)}",
        ]
        sentences.append(f"Continue with {' '.join(call)}.")
    return f"[{' '.join(sentences)}]"


def render_file_read(
    name: str, result: CallToolResult, moved_from: tuple[str, float] | None = None, project: str | None = None
) -> CallToolResult:
    """Expose file text directly, a continuation or version note when needed, and structured fields."""
    if result.is_error:
        return result
    failed, data = decode_result(result)
    require(not failed and isinstance(data.get("content"), str), "Invalid file-read result")
    # One text block: Gemini passes only the last block of a result to its model, so a note in a
    # block of its own hid the file body from it on every partial read (2026-11-30).
    note = read_note(name, data, moved_from, project)
    text = data["content"] if note is None else f"{data['content']}\n\n{note}"
    return result.model_copy(update={"content": [TextContent(type="text", text=text)], "structured_content": data})

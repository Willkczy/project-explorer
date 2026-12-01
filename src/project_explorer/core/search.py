import json
import os
import selectors
import signal
import subprocess
import time
from bisect import bisect_right

from .files import collect_searchable_files
from .paths import active_worktree, resolve_project_path
from .secret_scan import withhold

MAX_MATCHES = 20
MAX_MATCH_LINE_CHARS = 200
MAX_CONTEXT_LINES = 3
MAX_OUTPUT_BYTES = 64_000
TIMEOUT_SECONDS = 5


def _run_rg(needle: str, data: bytes, deadline: float, flags=("--ignore-case",)) -> tuple[bytes, bool]:
    """Feed only captured bytes to rg, with bounded I/O and process cleanup."""
    process = subprocess.Popen(
        ["rg", "--no-config", "--json", "--fixed-strings", *flags, "--", needle, "-"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    output = bytearray()
    output_capped = False
    written = 0
    success = False

    try:
        os.set_blocking(process.stdin.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE, "input")
            selector.register(process.stdout, selectors.EVENT_READ, "output")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Search timed out")
                ready = selector.select(remaining)
                if not ready:
                    raise TimeoutError("Search timed out")
                for key, _ in ready:
                    if key.data == "input":
                        try:
                            written += os.write(process.stdin.fileno(), data[written : written + 4096])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            written = len(data)
                        if written == len(data):
                            selector.unregister(process.stdin)
                            process.stdin.close()
                    else:
                        chunk = os.read(process.stdout.fileno(), 4096)
                        if not chunk:
                            selector.unregister(process.stdout)
                            continue
                        available = MAX_OUTPUT_BYTES - len(output)
                        output.extend(chunk[:available])
                        if len(chunk) > available:
                            output_capped = True
                            break
                if output_capped:
                    break

        if not output_capped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Search timed out")
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise TimeoutError("Search timed out") from None
            if process.returncode not in (0, 1):
                raise RuntimeError("ripgrep search failed")
            success = True
        return bytes(output), output_capped
    finally:
        try:
            if not success:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # macOS answers EPERM, not ESRCH, when ripgrep has exited and is not reaped yet.
                    pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        finally:
            process.stdin.close()
            process.stdout.close()


def validate_query(query) -> str:
    """Return the stripped fixed-string needle, or raise ValueError."""
    if not isinstance(query, str):
        raise ValueError("Invalid search query")
    needle = query.strip()
    if not needle or len(needle) > 100 or any(c in needle for c in "\n\r\x00"):
        raise ValueError("Invalid search query")
    return needle


def validate_options(case_sensitive=False, whole_word=False, context_lines=0) -> None:
    if type(case_sensitive) is not bool:
        raise ValueError("case_sensitive must be a boolean")
    if type(whole_word) is not bool:
        raise ValueError("whole_word must be a boolean")
    if type(context_lines) is not int or not 0 <= context_lines <= MAX_CONTEXT_LINES:
        raise ValueError(f"context_lines must be between 0 and {MAX_CONTEXT_LINES}")


def search_project_files(
    query: str,
    path: str = ".",
    case_sensitive: bool = False,
    whole_word: bool = False,
    context_lines: int = 0,
) -> dict:
    """Search captured, authorized file bytes with ripgrep's matching rules.

    In a worktree, lines with a secret-like value are withheld, as at a ref.
    """
    needle = validate_query(query)
    validate_options(case_sensitive, whole_word, context_lines)
    if not resolve_project_path(path).is_dir():
        raise ValueError("Path is not a directory")
    deadline = time.monotonic() + TIMEOUT_SECONDS
    return search_listing(
        needle,
        collect_searchable_files(path),
        deadline,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
        context_lines=context_lines,
        scrub=withhold if active_worktree() is not None else None,
    )


def search_listing(
    needle: str,
    listing: dict,
    deadline: float,
    *,
    case_sensitive: bool = False,
    whole_word: bool = False,
    context_lines: int = 0,
    scrub=None,
) -> dict:
    """Match captured bytes ({"files", "contents", "truncated"}) with rg.

    Both the working tree and committed refs use this, with options already
    validated. scrub, when given, maps each whole returned line, match or
    context, before it is cut to MAX_MATCH_LINE_CHARS. When more than
    MAX_MATCHES lines match, the result adds files_with_matches (each file's
    match count and how many are shown) and a note on how to see the rest.
    """
    result = {
        "query": needle,
        "matches": [],
        "files_considered": len(listing["files"]),
        "truncated": listing["truncated"],
    }

    # A newline prevents cross-file matches when a file has no final newline.
    # These offsets let us map stdin line numbers back to each original file.
    chunks = []
    starts = []
    paths = []
    line_cursor = 1
    for path in listing["files"]:
        data = listing["contents"].get(path, b"")
        if not data or b"\x00" in data:
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not data.endswith(b"\n"):
            data += b"\n"
        starts.append(line_cursor)
        paths.append(path)
        line_cursor += data.count(b"\n")
        chunks.append(data)

    if time.monotonic() >= deadline:
        raise TimeoutError("Search timed out")
    if not chunks:
        return result

    flags = ["--case-sensitive" if case_sensitive else "--ignore-case"]
    if whole_word:
        flags.append("--word-regexp")
    if context_lines:
        flags.append(f"--context={context_lines}")
    output, capped = _run_rg(needle, b"".join(chunks), deadline, flags)
    result["truncated"] |= capped
    event_lines = output.split(b"\n")
    if capped and not output.endswith(b"\n"):
        event_lines.pop()

    def render(text):
        return (text if scrub is None else scrub(text)).strip()[:MAX_MATCH_LINE_CHARS]

    # Match and context events map back to (file index, line in file) the same
    # way, so context from a neighbouring file in the joined stdin is never used.
    # Every match is counted, even past MAX_MATCHES, so a file whose matches all
    # fall after the cut is still named in files_with_matches.
    found = []
    counts = [0] * len(paths)
    lines = {}
    for raw in event_lines:
        if not raw:
            continue
        event = json.loads(raw)
        kind = event.get("type")
        if kind not in ("match", "context") or (kind == "context" and not context_lines):
            continue
        data = event["data"]
        line = data["line_number"]
        index = bisect_right(starts, line) - 1
        content = data["lines"].get("text")
        if index < 0 or line >= line_cursor or content is None:
            continue
        key = (index, line - starts[index] + 1)
        lines[key] = content
        if kind == "match":
            counts[index] += 1
            if len(found) < MAX_MATCHES:
                found.append(key)

    total = sum(counts)
    if total > len(found):
        result["truncated"] = True
        shown = [0] * len(paths)
        for index, _ in found:
            shown[index] += 1
        result["files_with_matches"] = [
            {"path": paths[index], "matches": counts[index], "shown": shown[index]}
            for index in range(len(paths))
            if counts[index]
        ]
        bound = "at least " if capped else ""
        result["note"] = (
            f"Showing {len(found)} of {bound}{total} matches. files_with_matches gives every file's match "
            "count, including files with none shown. To see the rest, search again with path set to a "
            "narrower directory or with a more specific query."
            + (" Counts stop at the search output limit, so they are lower bounds." if capped else "")
        )

    for index, line in found:
        match = {"path": paths[index], "line": line, "content": render(lines[index, line])}
        if context_lines:
            match["before"] = [
                {"line": number, "content": render(lines[index, number])}
                for number in range(line - context_lines, line)
                if (index, number) in lines
            ]
            match["after"] = [
                {"line": number, "content": render(lines[index, number])}
                for number in range(line + 1, line + context_lines + 1)
                if (index, number) in lines
            ]
        result["matches"].append(match)
    return result

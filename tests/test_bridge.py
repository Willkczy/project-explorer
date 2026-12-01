import io
import json
import logging
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp import Client
from mcp.types import CallToolResult, TextContent

from project_explorer.bridge import app as bridge_app
from project_explorer.bridge.app import ProjectBackend
from project_explorer.bridge.auth import OAuthConfig, OwnerTokenVerifier
from project_explorer.bridge.results import RefVersions, render_file_read
from project_explorer.bridge.trace import TraceRecorder
from project_explorer.core import server as stdio_server
from project_explorer.core.read import render_line_range
from project_explorer.core.tools import TOOL_NAMES as TOOLS

ROOT = Path(__file__).resolve().parents[1]

SHA = "0123456789abcdef0123456789abcdef01234567"
NEWER = "89abcdef0123456789abcdef0123456789abcdef"


def backend(data):
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))])


def render_lines(text, start_line=1, end_line=400):
    # Use the backend renderer so the note tracks how truncated is really set.
    return render_line_range("src/big.py", text.encode("utf-8"), start_line, end_line)


def note_of(result):
    """The note after the file body in a file-read result's only text block, or None."""
    (item,) = result.content
    body = result.structured_content["content"]
    if not item.text.startswith(body):
        raise AssertionError("text block does not start with the file body")
    rest = item.text[len(body) :]
    if not rest:
        return None
    if not rest.startswith("\n\n"):
        raise AssertionError(f"note is not separated from the body: {rest[:40]!r}")
    return rest[2:]


class FileReadResultTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "path": "src/app.py",
            "start_line": 1,
            "end_line": 2,
            "total_lines": 2,
            "content": '1: def greeting():\n2:     return "hello demo_needle"',
            "has_more": False,
            "truncated": False,
        }
        self.backend = backend(self.data)
        self.long_read = {
            "path": "src/app.py",
            "start_line": 1,
            "end_line": 400,
            "total_lines": 468,
            "content": "\n".join(f"{n}: private_line_{n}" for n in range(1, 401)),
            "has_more": True,
            "truncated": False,
        }

    def assert_body_then_note(self, data, result, note):
        # Body and note share one block: Gemini shows its model only the last block of a result.
        self.assertFalse(result.is_error)
        self.assertEqual([item.text for item in result.content], [f"{data['content']}\n\n{note}"])
        self.assertEqual(result.structured_content, data)

    def test_file_body_is_available_in_both_mcp_channels(self):
        result = render_file_read("read_project_file", self.backend).model_dump(mode="json", by_alias=True)
        self.assertFalse(result["isError"])
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(result["content"][0]["text"], self.data["content"])
        self.assertEqual(result["structuredContent"], self.data)
        self.assertEqual(
            result["structuredContent"]["content"].splitlines(),
            [
                "1: def greeting():",
                '2:     return "hello demo_needle"',
            ],
        )

    def test_error_is_not_reinterpreted_as_file_content(self):
        error = CallToolResult(is_error=True, content=[TextContent(type="text", text="Access denied")])
        result = render_file_read("read_project_file", error)
        self.assertTrue(result.is_error)
        self.assertIsNone(result.structured_content)
        self.assertEqual(result.content[0].text, "Access denied")

    def test_project_read_note_says_how_to_continue(self):
        for start, end, total, expected in (
            (
                1,
                400,
                468,
                "Showing lines 1-400 of 468; 68 more lines not shown. Continue with "
                'read_project_file path="src/app.py" start_line=401 end_line=468.',
            ),
            (
                401,
                800,
                2000,
                "Showing lines 401-800 of 2000; 1200 more lines not shown. Continue with "
                'read_project_file path="src/app.py" start_line=801 end_line=1200.',
            ),
            (
                1,
                399,
                400,
                "Showing lines 1-399 of 400; 1 more line not shown. Continue with "
                'read_project_file path="src/app.py" start_line=400 end_line=400.',
            ),
        ):
            with self.subTest(start=start, end=end, total=total):
                data = {**self.long_read, "start_line": start, "end_line": end, "total_lines": total}
                self.assert_body_then_note(data, render_file_read("read_project_file", backend(data)), f"[{expected}]")

    def test_ref_read_note_continues_from_resolved_commit(self):
        data = {"ref": "agent/feature", "commit": SHA, **self.long_read}
        result = render_file_read("read_file_at_ref", backend(data))
        self.assert_body_then_note(
            data,
            result,
            (
                f"[Showing lines 1-400 of 468; 68 more lines not shown. Continue with read_file_at_ref ref={SHA} "
                'path="src/app.py" start_line=401 end_line=468.]'
            ),
        )
        self.assertNotIn("agent/feature", note_of(result))

    def test_moved_branch_warns_before_continuation(self):
        data = {
            "ref": "agent/feature",
            "commit": NEWER,
            **self.long_read,
            "start_line": 401,
            "end_line": 800,
            "total_lines": 2000,
        }
        result = render_file_read("read_file_at_ref", backend(data), (SHA, 185))
        self.assert_body_then_note(
            data,
            result,
            (
                f"[agent/feature now points to commit {NEWER}, but a read through agent/feature 3 minutes ago "
                f"returned commit {SHA}; text read before this call may come from the older version. Pass "
                f"ref={NEWER} to keep one version, and re-read earlier parts you rely on. Showing lines 401-800 "
                f"of 2000; 1200 more lines not shown. Continue with read_file_at_ref ref={NEWER} "
                'path="src/app.py" start_line=801 end_line=1200.]'
            ),
        )

    def test_note_names_the_project_to_continue_in(self):
        result = render_file_read("read_project_file", backend(self.long_read), project="api")
        self.assertEqual(
            note_of(result),
            (
                '[Showing lines 1-400 of 468; 68 more lines not shown. Continue with read_project_file project="api" '
                'path="src/app.py" start_line=401 end_line=468.]'
            ),
        )
        data = {"ref": "main", "commit": SHA, **self.long_read}
        result = render_file_read("read_file_at_ref", backend(data), project="api")
        self.assertIn(
            f'Continue with read_file_at_ref project="api" ref={SHA} path="src/app.py" start_line=401', note_of(result)
        )

    def test_moved_branch_warns_on_a_complete_read(self):
        data = {"ref": "HEAD", "commit": NEWER, **self.data}
        result = render_file_read("read_file_at_ref", backend(data), (SHA, 10))
        self.assert_body_then_note(
            data,
            result,
            (
                f"[HEAD now points to commit {NEWER}, but a read through HEAD less than a minute ago returned "
                f"commit {SHA}; text read before this call may come from the older version. Pass ref={NEWER} to "
                "keep one version, and re-read earlier parts you rely on.]"
            ),
        )

    def test_cut_long_lines_are_named(self):
        # Line 3 only looks like a cut line; render_line_range left it whole.
        text = "short\n" + "x" * 2500 + "\nends with [line truncated]\n" + "y" * 2001 + "\n"
        data = render_lines(text)
        self.assertTrue(data["truncated"])
        self.assertFalse(data["has_more"])
        self.assert_body_then_note(
            data,
            render_file_read("read_project_file", backend(data)),
            (
                "[Lines 2, 4 are longer than 2,000 characters and cut at that length (marked [line truncated]); "
                "reading again does not return the rest.]"
            ),
        )

    def test_cut_line_with_more_lines_keeps_continuation(self):
        data = {"ref": "HEAD", "commit": SHA, **render_lines("short\n" + "x" * 2001 + "\nlast\n", 1, 2)}
        self.assertTrue(data["truncated"] and data["has_more"])
        self.assert_body_then_note(
            data,
            render_file_read("read_file_at_ref", backend(data)),
            (
                "[Showing lines 1-2 of 3; 1 more line not shown. Line 2 is longer than 2,000 characters and cut "
                "at that length (marked [line truncated]); reading again does not return the rest. Continue with "
                f'read_file_at_ref ref={SHA} path="src/big.py" start_line=3 end_line=3.]'
            ),
        )

    def test_output_limit_stop_is_described(self):
        data = render_lines("\n".join("z" * 1999 for _ in range(30)))
        self.assertEqual((data["end_line"], data["truncated"], data["has_more"]), (19, True, True))
        self.assert_body_then_note(
            data,
            render_file_read("read_project_file", backend(data)),
            (
                "[Showing lines 1-19 of 30; 11 more lines not shown. This read stopped at the 40,000-character "
                'limit. Continue with read_project_file path="src/big.py" start_line=20 end_line=30.]'
            ),
        )

    def test_trace_records_presence_without_source_or_query(self):
        output = io.StringIO()
        TraceRecorder(output).record(
            "read_project_file",
            {"path": "src/app.py", "start_line": 1, "end_line": 2, "query": "PRIVATE_QUERY"},
            render_file_read("read_project_file", self.backend),
            0.012,
        )
        saved = output.getvalue()
        record = json.loads(saved)
        self.assertFalse(record["is_error"])
        self.assertEqual(record["file_content_chars"], len(self.data["content"]))
        self.assertTrue(record["has_structured_content"])
        self.assertEqual((record["total_lines"], record["has_more"], record["truncated"]), (2, False, False))
        self.assertEqual(record["arguments"]["query_chars"], len("PRIVATE_QUERY"))
        self.assertNotIn("PRIVATE_QUERY", saved)
        self.assertNotIn("hello demo_needle", saved)

    def test_trace_of_partial_ref_read_records_extent_not_text(self):
        data = {"ref": "agent/feature", "commit": SHA, **self.long_read}
        result = render_file_read("read_file_at_ref", backend(data))
        output = io.StringIO()
        TraceRecorder(output).record(
            "read_file_at_ref",
            {"ref": "agent/feature", "path": "src/app.py", "start_line": 1, "end_line": 400},
            result,
            0.02,
        )
        saved = output.getvalue()
        record = json.loads(saved)
        self.assertEqual(record["file_content_chars"], len(data["content"]))
        self.assertEqual(record["text_chars"], len(result.content[0].text))
        self.assertGreater(record["text_chars"], len(data["content"]))
        self.assertEqual(
            (record["returned_end_line"], record["total_lines"], record["has_more"], record["truncated"]),
            (400, 468, True, False),
        )
        self.assertNotIn("private_line", saved)
        self.assertNotIn("Continue with", saved)

    def test_trace_flags_a_moved_ref_without_commits(self):
        output = io.StringIO()
        data = {"ref": "agent/feature", "commit": NEWER, **self.data}
        TraceRecorder(output).record(
            "read_file_at_ref",
            {"ref": "agent/feature", "path": "src/app.py"},
            render_file_read("read_file_at_ref", backend(data), (SHA, 60)),
            0.01,
            ref_moved=True,
        )
        record = json.loads(output.getvalue())
        self.assertIs(record["ref_moved"], True)
        self.assertNotIn(SHA, output.getvalue())
        output = io.StringIO()
        TraceRecorder(output).record(
            "read_file_at_ref",
            {"ref": "agent/feature", "path": "src/app.py"},
            render_file_read("read_file_at_ref", backend(data)),
            0.01,
        )
        self.assertNotIn("ref_moved", json.loads(output.getvalue()))

    def test_trace_retains_latest_record_with_bounded_storage(self):
        output = io.StringIO("old record\n" * 200)
        output.seek(0, 2)
        trace = TraceRecorder(output)
        trace.MAX_BYTES = 512
        trace.record("get_git_status", {}, CallToolResult(content=[]), 0.01)
        saved = output.getvalue()
        self.assertLessEqual(len(saved), trace.MAX_BYTES)
        self.assertEqual(json.loads(saved)["tool"], "get_git_status")

    def test_trace_records_search_options_without_query(self):
        output = io.StringIO()
        arguments = {
            "query": "PRIVATE_QUERY",
            "path": "src",
            "case_sensitive": True,
            "whole_word": False,
            "context_lines": 2,
            "ref": "agent/x",
        }
        TraceRecorder(output).record("search_project", arguments, backend({"matches": []}), 0.01)
        saved = output.getvalue()
        self.assertEqual(
            json.loads(saved)["arguments"],
            {
                "path": "src",
                "ref": "agent/x",
                "case_sensitive": True,
                "whole_word": False,
                "context_lines": 2,
                "query_chars": len("PRIVATE_QUERY"),
            },
        )
        self.assertNotIn("PRIVATE_QUERY", saved)


def ref_read(ref, commit, path="src/app.py"):
    return backend(
        {
            "ref": ref,
            "commit": commit,
            "path": path,
            "start_line": 1,
            "end_line": 1,
            "total_lines": 1,
            "content": "1: x",
            "has_more": False,
            "truncated": False,
        }
    )


class RefVersionTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.versions = RefVersions(clock=lambda: self.now)

    def observe(self, ref, commit, name="read_file_at_ref", path="src/app.py"):
        return self.versions.observe(name, {"ref": ref, "path": path}, ref_read(ref, commit, path))

    def test_a_branch_that_moves_reports_the_previous_commit_once(self):
        self.assertIsNone(self.observe("agent/x", SHA))
        self.now += 30
        self.assertIsNone(self.observe("agent/x", SHA, path="src/other.py"))
        self.now += 90
        # Any file read through the same name counts: the branch moved, not the file.
        self.assertEqual(self.observe("agent/x", NEWER, path="src/third.py"), (SHA, 90))
        self.assertIsNone(self.observe("agent/x", NEWER))

    def test_full_shas_errors_and_other_tools_are_not_tracked(self):
        self.assertIsNone(self.observe(SHA, SHA))
        self.assertNotIn(SHA, self.versions.seen)
        error = CallToolResult(is_error=True, content=[TextContent(type="text", text="Unknown ref")])
        self.assertIsNone(self.versions.observe("read_file_at_ref", {"ref": "agent/x"}, error))
        self.assertIsNone(self.observe("agent/x", SHA, name="search_project"))
        self.assertIsNone(
            self.versions.observe(
                "read_project_file", {"path": "src/app.py"}, backend({"path": "src/app.py", "content": "1: x"})
            )
        )
        self.assertEqual(dict(self.versions.seen), {})

    def test_tracked_refs_are_bounded(self):
        for number in range(RefVersions.MAX_REFS + 5):
            self.observe(f"agent/{number}", SHA)
        self.assertEqual(len(self.versions.seen), RefVersions.MAX_REFS)
        self.assertNotIn("agent/0", self.versions.seen)
        self.assertIn(f"agent/{RefVersions.MAX_REFS + 4}", self.versions.seen)


class FakeBackend:
    """Stand-in for the stdio backend session; records what the bridge forwards."""

    def __init__(self):
        self.calls = []
        self.respond = None

    async def initialize(self):
        pass

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in TOOLS])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.respond is not None:
            return self.respond(name, arguments)
        return backend(
            {
                "path": "src/app.py",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
                "content": "1: x",
                "has_more": False,
                "truncated": False,
            }
        )


@asynccontextmanager
async def fake_bridge(test, **options):
    """Start the bridge on fake backends; yield its MCP server and a fake per launch command.

    Each backend's launch command is one word that names its fake.
    """
    fakes = {}
    servers = []

    class CapturingServer(bridge_app.MCPServer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    @asynccontextmanager
    async def fake_stdio(parameters, errlog):
        yield fakes.setdefault(parameters.command, FakeBackend()), None

    @asynccontextmanager
    async def fake_session(reader, _writer):
        yield reader

    # The HTTP session manager logs its start and stop at INFO.
    logging.disable(logging.INFO)
    test.addCleanup(logging.disable, logging.NOTSET)
    with (
        patch.object(bridge_app, "MCPServer", CapturingServer),
        patch.object(bridge_app, "stdio_client", fake_stdio),
        patch.object(bridge_app, "ClientSession", fake_session),
    ):
        app = bridge_app.create_app(**options)
        async with app.router.lifespan_context(app):
            yield servers[0], fakes


def error_text(result):
    return " ".join(item.text for item in result.content)


class BridgeForwardingTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def bridge(self):
        """Start the bridge on one fake backend; yield its MCP server and the backend."""
        async with fake_bridge(self, backend=(["only"], {})) as (server, fakes):
            yield server, fakes["only"]

    async def test_one_backend_keeps_the_tools_without_a_project_argument(self):
        async with self.bridge() as (server, _):
            tools = await server.list_tools()
        self.assertEqual({tool.name for tool in tools}, TOOLS)
        self.assertTrue(all("project" not in tool.input_schema["properties"] for tool in tools))

    async def test_the_bridge_offers_the_stdio_servers_tools_unchanged(self):
        # Both are built from core.tools, so a tool cannot differ between stdio and HTTP.
        async with self.bridge() as (server, _):
            offered = {tool.name: tool for tool in await server.list_tools()}
        expected = {tool.name: tool for tool in await stdio_server.mcp.list_tools()}
        self.assertEqual(set(offered), set(expected))
        for name, tool in expected.items():
            with self.subTest(tool=name):
                self.assertTrue(tool.description)
                self.assertEqual(offered[name].description, tool.description)
                self.assertEqual(offered[name].input_schema, tool.input_schema)
                self.assertEqual(offered[name].annotations, tool.annotations)
                self.assertTrue(tool.annotations.read_only_hint)

    async def test_defaults_are_forwarded_and_omitted_optional_arguments_are_not(self):
        async with self.bridge() as (server, fake):
            for name, given, forwarded in (
                ("list_directory", {}, {"path": "."}),
                ("get_project_tree", {}, {"path": ".", "max_depth": 2}),
                ("get_project_tree", {"ref": "agent/x"}, {"path": ".", "max_depth": 2, "ref": "agent/x"}),
                (
                    "search_project",
                    {"query": "needle", "worktree": "agent/x"},
                    {
                        "query": "needle",
                        "path": ".",
                        "case_sensitive": False,
                        "whole_word": False,
                        "context_lines": 0,
                        "worktree": "agent/x",
                    },
                ),
                ("get_git_status", {}, {}),
                ("get_git_diff", {"path": "src/app.py"}, {"path": "src/app.py", "staged": False}),
                ("list_git_refs", {}, {}),
                ("get_git_log", {"ref": "main"}, {"ref": "main", "limit": 20}),
                ("get_git_log", {"ref": "main", "base": "HEAD"}, {"ref": "main", "limit": 20, "base": "HEAD"}),
                ("compare_git_refs", {"head": "agent/x"}, {"head": "agent/x", "base": "HEAD"}),
                (
                    "get_git_ref_diff",
                    {"head": "agent/x", "path": "src/app.py"},
                    {"head": "agent/x", "path": "src/app.py", "base": "HEAD"},
                ),
            ):
                with self.subTest(tool=name, given=given):
                    await server.call_tool(name, given)
                    self.assertEqual(fake.calls[-1], (name, forwarded))

    async def test_end_line_is_optional_and_forwarded_only_when_given(self):
        async with self.bridge() as (server, fake):
            schemas = {tool.name: tool.input_schema for tool in await server.list_tools()}
            for name, base in (
                ("read_project_file", {"path": "src/app.py"}),
                ("read_file_at_ref", {"ref": "agent/x", "path": "src/app.py"}),
            ):
                with self.subTest(tool=name):
                    self.assertNotIn("end_line", schemas[name].get("required", []))
                    self.assertIsNone(schemas[name]["properties"]["end_line"]["default"])
                    for arguments in ({**base, "start_line": 401}, {**base, "start_line": 401, "end_line": 450}):
                        await server.call_tool(name, arguments)
                        self.assertEqual(fake.calls[-1], (name, arguments))

    async def test_bridge_warns_when_a_branch_moves_between_reads(self):
        commits = iter([SHA, SHA, NEWER])
        async with self.bridge() as (server, fake):
            fake.respond = lambda name, arguments: ref_read(arguments["ref"], next(commits))
            arguments = {"ref": "agent/x", "path": "src/app.py"}
            first = await server.call_tool("read_file_at_ref", arguments)
            same = await server.call_tool("read_file_at_ref", arguments)
            moved = await server.call_tool("read_file_at_ref", arguments)
        self.assertEqual([note_of(result) for result in (first, same)], [None, None])
        self.assertEqual(len(moved.content), 1)
        self.assertTrue(note_of(moved).startswith(f"[agent/x now points to commit {NEWER}, but a read"))
        self.assertIn(f"returned commit {SHA}", note_of(moved))

    async def test_tree_and_search_forward_ref_only_when_given(self):
        async with self.bridge() as (server, fake):
            await server.call_tool("get_project_tree", {})
            self.assertEqual(fake.calls[-1], ("get_project_tree", {"path": ".", "max_depth": 2}))
            await server.call_tool("get_project_tree", {"path": "src", "max_depth": 3, "ref": "agent/x"})
            self.assertEqual(fake.calls[-1], ("get_project_tree", {"path": "src", "max_depth": 3, "ref": "agent/x"}))
            defaults = {"path": ".", "case_sensitive": False, "whole_word": False, "context_lines": 0}
            await server.call_tool("search_project", {"query": "needle"})
            self.assertEqual(fake.calls[-1], ("search_project", {"query": "needle", **defaults}))
            await server.call_tool("search_project", {"query": "needle", "ref": SHA})
            self.assertEqual(fake.calls[-1], ("search_project", {"query": "needle", **defaults, "ref": SHA}))

    async def test_search_options_are_forwarded(self):
        options = {"path": "src", "case_sensitive": True, "whole_word": True, "context_lines": 3}
        async with self.bridge() as (server, fake):
            schema = {tool.name: tool.input_schema for tool in await server.list_tools()}["search_project"]
            self.assertEqual(schema["required"], ["query"])
            self.assertEqual(
                {name: schema["properties"][name]["default"] for name in options},
                {"path": ".", "case_sensitive": False, "whole_word": False, "context_lines": 0},
            )
            await server.call_tool("search_project", {"query": "needle", "ref": "agent/x", **options})
            self.assertEqual(fake.calls[-1], ("search_project", {"query": "needle", **options, "ref": "agent/x"}))


class MultiProjectBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.traces = {name: io.StringIO() for name in ("api", "web")}

    @asynccontextmanager
    async def bridge(self):
        projects = [ProjectBackend(name, ([name], {}), TraceRecorder(self.traces[name])) for name in ("api", "web")]
        async with fake_bridge(self, projects=projects) as (server, fakes):
            yield server, fakes

    async def test_every_tool_requires_a_project_and_list_projects_names_them(self):
        async with self.bridge() as (server, _):
            tools = {tool.name: tool for tool in await server.list_tools()}
            listing = await server.call_tool("list_projects", {})
        self.assertEqual(set(tools), TOOLS | {"list_projects"})
        for name in TOOLS:
            with self.subTest(tool=name):
                schema = tools[name].input_schema
                self.assertEqual(list(schema["properties"])[0], "project")
                self.assertIn("project", schema["required"])
                self.assertEqual(schema["properties"]["project"]["type"], "string")
                self.assertIn("list_projects", schema["properties"]["project"]["description"])
                self.assertTrue(tools[name].annotations.read_only_hint)
        # The other parameters and their defaults are unchanged.
        self.assertEqual(tools["search_project"].input_schema["required"], ["project", "query"])
        self.assertIsNone(tools["read_project_file"].input_schema["properties"]["end_line"]["default"])
        self.assertNotIn("project", tools["list_projects"].input_schema["properties"])
        self.assertEqual(listing.structured_content, {"projects": [{"name": "api"}, {"name": "web"}]})
        # The names come from list_projects, not the instructions ChatGPT caches.
        self.assertIn("call list_projects first", server.instructions)
        self.assertNotIn("api, web", server.instructions)

    async def test_calls_reach_only_the_named_project_without_the_project_argument(self):
        async with self.bridge() as (server, fakes):
            await server.call_tool("read_project_file", {"project": "web", "path": "src/app.py"})
            await server.call_tool("search_project", {"project": "api", "query": "needle"})
        self.assertEqual(fakes["web"].calls, [("read_project_file", {"path": "src/app.py", "start_line": 1})])
        self.assertEqual([name for name, _ in fakes["api"].calls], ["search_project"])
        self.assertEqual(
            [json.loads(line)["tool"] for line in self.traces["web"].getvalue().splitlines()], ["read_project_file"]
        )
        self.assertEqual(
            [json.loads(line)["tool"] for line in self.traces["api"].getvalue().splitlines()], ["search_project"]
        )

    async def test_unknown_or_missing_project_is_refused_with_the_usable_names(self):
        async with self.bridge() as (server, fakes):
            # What a connected client, and so the model, receives.
            async with Client(server) as client:
                unknown = await client.call_tool("get_git_status", {"project": "../api"})
                missing = await client.call_tool("get_git_status", {})
        self.assertTrue(unknown.is_error)
        self.assertIn("Unknown project; available projects: api, web", error_text(unknown))
        self.assertNotIn("../api", error_text(unknown))
        self.assertTrue(missing.is_error)
        self.assertEqual(fakes["api"].calls + fakes["web"].calls, [])

    async def test_same_branch_name_in_two_projects_is_not_a_moved_branch(self):
        async with self.bridge() as (server, fakes):
            fakes["api"].respond = lambda name, arguments: ref_read(arguments["ref"], SHA)
            fakes["web"].respond = lambda name, arguments: ref_read(arguments["ref"], NEWER)
            results = [
                await server.call_tool("read_file_at_ref", {"project": project, "ref": "main", "path": "src/app.py"})
                for project in ("api", "web", "api")
            ]
        self.assertEqual([note_of(result) for result in results], [None, None, None])
        self.assertNotIn("ref_moved", self.traces["api"].getvalue() + self.traces["web"].getvalue())

    async def test_projects_need_distinct_names(self):
        with self.assertRaisesRegex(RuntimeError, "own name"):
            bridge_app.create_app(projects=[ProjectBackend("api", (["a"], {})), ProjectBackend("api", (["b"], {}))])
        with self.assertRaisesRegex(RuntimeError, "either one backend"):
            bridge_app.create_app(backend=(["a"], {}), projects=[ProjectBackend("api", (["a"], {}))])


class UnauthenticatedLocalTests(unittest.TestCase):
    """A real project is served without OAuth only when unauthenticated_local says so."""

    def setUp(self):
        config = OAuthConfig(
            "https://mcp.example/mcp",
            "https://issuer.example/",
            "https://issuer.example/.well-known/jwks.json",
            ("owner-id",),
        )
        self.oauth = {"auth": config.settings(), "token_verifier": OwnerTokenVerifier(config)}
        self.backend = (["never-started"], {})

    def test_a_real_project_without_oauth_or_the_switch_is_refused(self):
        for options in (
            {},
            {"auth": self.oauth["auth"]},
            {"token_verifier": self.oauth["token_verifier"]},
            {"unauthenticated_local": False},
        ):
            with self.subTest(options=sorted(options)), self.assertRaisesRegex(RuntimeError, "requires OAuth"):
                bridge_app.create_app(synthetic=False, backend=self.backend, **options)
        with self.assertRaisesRegex(RuntimeError, "requires OAuth"):
            bridge_app.create_app(synthetic=False, projects=[ProjectBackend("api", self.backend)])

    def test_the_switch_takes_no_oauth_and_no_synthetic_demo(self):
        for options in ({"auth": self.oauth["auth"]}, {"token_verifier": self.oauth["token_verifier"]}, self.oauth):
            with self.subTest(options=sorted(options)), self.assertRaisesRegex(RuntimeError, "pass no auth"):
                bridge_app.create_app(synthetic=False, unauthenticated_local=True, backend=self.backend, **options)
        with self.assertRaisesRegex(RuntimeError, "only to a real project"):
            bridge_app.create_app(backend=self.backend, unauthenticated_local=True)
        with self.assertRaisesRegex(RuntimeError, "policy-bound backend"):
            bridge_app.create_app(synthetic=False, unauthenticated_local=True)
        bridge_app.create_app(synthetic=False, unauthenticated_local=True, backend=self.backend)
        bridge_app.create_app(
            synthetic=False, unauthenticated_local=True, projects=[ProjectBackend("api", self.backend)]
        )


if __name__ == "__main__":
    unittest.main()

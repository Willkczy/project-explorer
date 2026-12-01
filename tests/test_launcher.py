import asyncio
import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2 as httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from project_explorer import cli
from project_explorer.bridge.results import decode_result
from project_explorer.core.policy import ProjectPolicy
from project_explorer.core.tools import TOOL_NAMES as TOOLS
from project_explorer.demo.workspace import seed_workspace
from project_explorer.launcher import container, ngrok, preflight, profiles
from project_explorer.launcher import serve as serving

CONNECTION = {
    "public_url": "https://mcp.example/mcp",
    "oauth": {
        "issuer": "https://issuer.example/",
        "jwks_url": "https://issuer.example/.well-known/jwks.json",
        "allowed_subjects": ["owner-id"],
    },
}


class ProjectLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "source"
        (self.root / ".git").mkdir(parents=True)
        (self.root / ".git/config").write_text(
            "[core]\nrepositoryformatversion=0\nfilemode=false\n"
            '[filter "unsafe"]\nclean=DO_NOT_EXECUTE\n'
            "[include]\npath=DO_NOT_READ\n"
            '[remote "origin"]\nurl=https://DO_NOT_COPY@example.invalid/repo\n'
        )
        (self.root / "backend/app").mkdir(parents=True)
        (self.root / "backend/app/main.py").write_text("safe = True\n")
        (self.root / "README.md").write_text("# Synthetic test repository\n")
        (self.root / "data").mkdir()
        (self.root / "data/resume.txt").write_text("SYNTHETIC_EXCLUDED\n")
        self.policy_data = {
            "version": 1,
            "name": "launch-test",
            "allowed_directories": ["backend/app"],
            "allowed_files": ["README.md"],
            "allowed_extensions": [".py"],
            "excluded_directories": ["data"],
        }
        self.policy = ProjectPolicy.from_dict(self.policy_data)
        self.exporter = self.base / "exporter"
        self.exporter.mkdir()
        self.policy_path = self.base / "policy.json"
        self.policy_path.write_text(json.dumps(self.policy_data))

    def run_quietly(self, function, *args):
        """Call function with project state under the test exporter; return its result and output."""
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(self.exporter / ".local")}),
            patch("sys.stdout", new=output),
        ):
            result = function(*args)
        return result, output.getvalue()

    def configured_project(self, name, connection):
        state = self.exporter / ".local" / "projects" / name
        state.mkdir(parents=True)
        (state / "config.json").write_text(json.dumps({"version": 1, "name": name, **connection}))
        return state / "config.json"

    def test_git_configuration_does_not_copy_executable_or_remote_settings(self):
        result = preflight.safe_git_config(self.root)
        for forbidden in ("DO_NOT_EXECUTE", "DO_NOT_READ", "DO_NOT_COPY", "[filter", "[include", "[remote"):
            self.assertNotIn(forbidden, result)
        self.assertIn("filemode = false", result)
        self.assertIn("hooksPath = /dev/null", result)

    def test_manifest_never_opens_runtime_data(self):
        original = preflight.regular_bytes
        opened = []

        def record(path, *args, **kwargs):
            opened.append(Path(path).relative_to(self.root).as_posix())
            return original(path, *args, **kwargs)

        with patch.object(preflight, "regular_bytes", side_effect=record):
            manifest = preflight.export_manifest(self.root, self.policy)
        self.assertEqual(manifest["files"], ["README.md", "backend/app/main.py"])
        self.assertNotIn("data/resume.txt", opened)

    def test_a_name_the_policy_does_not_share_is_skipped_whatever_it_contains(self):
        # A backslash is a legal character in a POSIX file name, and no tool can address it.
        (self.root / "notes\\draft.txt").write_text("not shared\n")
        (self.root / "odd\\dir").mkdir()
        (self.root / "odd\\dir" / "x.py").write_text("x = 1\n")
        manifest = preflight.export_manifest(self.root, self.policy)
        self.assertEqual(manifest["files"], ["README.md", "backend/app/main.py"])
        # Inside the shared set it stops the project instead of being left out silently.
        (self.root / "backend/app/bad\\name.py").write_text("x = 1\n")
        with self.assertRaisesRegex(ValueError, "Invalid path"):
            preflight.export_manifest(self.root, self.policy)

    def test_the_state_directory_is_private_whoever_creates_it(self):
        home = self.base / "fresh" / "state"
        with patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(home)}):
            self.assertEqual(profiles.ensure_home(), home)
            self.assertEqual(home.stat().st_mode & 0o777, 0o700)
            self.assertEqual(profiles.projects_dir(), home / "projects")
        link = self.base / "link"
        link.symlink_to(home)
        with patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(link)}):
            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                profiles.ensure_home()

    def test_secret_indicator_reports_location_without_value(self):
        synthetic_key = "sk-" + "a" * 40
        (self.root / "backend/app/main.py").write_text(f'KEY = "{synthetic_key}"\n')
        manifest = preflight.export_manifest(self.root, self.policy)
        self.assertEqual(
            manifest["secret_indicators"], [{"path": "backend/app/main.py", "line": 1, "kind": "provider-token"}]
        )
        self.assertNotIn(synthetic_key, json.dumps(manifest))

    def test_prepared_profile_is_private_and_backend_remains_read_only(self):
        with (
            patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(self.exporter / ".local")}),
            patch("sys.stdout", new=io.StringIO()),
        ):
            profile = profiles.prepare(self.root, self.policy_path)
            root, config, (command, _) = container.load_backend(profile)
        self.assertEqual(root, self.root)
        self.assertIsNone(config["public_url"])
        self.assertEqual(config["oauth"]["allowed_subjects"], [])
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"type=bind,src={self.root},dst=/workspace,readonly", command)
        self.assertIn("PROJECT_POLICY_FILE=/policy/project.json", command)
        self.assertEqual(command[command.index("--log-driver") + 1], "none")
        self.assertIn("DO_NOT_EXECUTE", (self.root / ".git/config").read_text())
        self.assertNotIn("DO_NOT_EXECUTE", (profile.parent / "git-config").read_text())

    def test_missing_oauth_cannot_start_a_private_backend(self):
        profile = self.base / "incomplete.json"
        profile.write_text(json.dumps({"public_url": None, "oauth": {}}))
        with patch.object(serving, "load_backend") as backend:
            with self.assertRaises(ValueError):
                serving.serve([profile], 8787)
        backend.assert_not_called()

    def test_projects_served_together_must_share_url_and_oauth_before_any_backend_starts(self):
        first = self.configured_project("first", CONNECTION)
        for change in (
            {"public_url": "https://other.example/mcp"},
            {"oauth": {**CONNECTION["oauth"], "allowed_subjects": ["owner-id", "someone-else"]}},
            {"oauth": {**CONNECTION["oauth"], "issuer": "https://other-issuer.example/"}},
        ):
            with self.subTest(change=change):
                other = self.base / "other.json"
                other.write_text(json.dumps({**CONNECTION, **change}))
                with patch.object(serving, "load_backend") as backend:
                    with self.assertRaisesRegex(RuntimeError, "must share them"):
                        serving.serve([first, other], 8787)
                backend.assert_not_called()
        incomplete = self.base / "incomplete.json"
        incomplete.write_text(json.dumps({"public_url": None, "oauth": {}}))
        with patch.object(serving, "load_backend") as backend:
            with self.assertRaises(ValueError):
                serving.serve([first, incomplete], 8787)
            with self.assertRaisesRegex(RuntimeError, "only once"):
                serving.serve([first, first], 8787)
        backend.assert_not_called()

    def test_new_project_copies_the_url_and_oauth_other_projects_share(self):
        self.configured_project("first", CONNECTION)
        self.configured_project("second", {**CONNECTION, "oauth": {**CONNECTION["oauth"]}})
        self.configured_project("unconfigured", {"public_url": None, "oauth": {}})
        profile, output = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        config = json.loads(profile.read_text())
        self.assertEqual((config["public_url"], config["oauth"]), (CONNECTION["public_url"], CONNECTION["oauth"]))
        self.assertIn("Copied public_url and OAuth settings from first, second", output)

    def test_new_project_copies_nothing_when_other_projects_disagree(self):
        self.configured_project("first", CONNECTION)
        self.configured_project("second", {**CONNECTION, "public_url": "https://other.example/mcp"})
        profile, output = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        config = json.loads(profile.read_text())
        self.assertIsNone(config["public_url"])
        self.assertEqual(config["oauth"]["allowed_subjects"], [])
        self.assertIn("different public_url or OAuth settings", output)

    def test_rerunning_prepare_applies_an_edited_policy_and_keeps_the_connection(self):
        profile, _ = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        config = {**json.loads(profile.read_text()), **CONNECTION}
        profile.write_text(json.dumps(config))
        _, output = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        self.assertIn("policy unchanged", output)

        (self.root / "docs").mkdir()
        (self.root / "docs/guide.md").write_text("# Guide\n")
        edited = {**self.policy_data, "allowed_files": ["docs/guide.md"], "allowed_refs": ["main"]}
        self.policy_path.write_text(json.dumps(edited))
        _, output = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        self.assertEqual(json.loads((profile.parent / "policy.json").read_text()), edited)
        self.assertEqual(
            json.loads((profile.parent / "manifest.json").read_text())["files"],
            ["backend/app/main.py", "docs/guide.md"],
        )
        self.assertEqual(json.loads(profile.read_text()), config)
        self.assertIn("Updated policy: 2 -> 2 files exposed", output)
        self.assertIn("  + docs/guide.md", output)
        self.assertIn("  - README.md", output)
        self.assertIn("allowed_refs: none -> main", output)
        self.assertIn("Restart serve", output)

    def test_rerunning_prepare_still_refuses_secret_like_values(self):
        profile, _ = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        before = (profile.parent / "policy.json").read_text()
        (self.root / "backend/app/keys.py").write_text('KEY = "' + "sk-" + "b" * 40 + '"\n')
        self.policy_path.write_text(json.dumps({**self.policy_data, "allowed_refs": ["main"]}))
        with self.assertRaisesRegex(RuntimeError, "secret-like"):
            self.run_quietly(profiles.prepare, self.root, self.policy_path)
        self.assertEqual((profile.parent / "policy.json").read_text(), before)

    def test_preview_lists_exposed_files_without_writing_project_state(self):
        (self.root / "notes").mkdir()
        listed = {
            **self.policy_data,
            "allowed_directories": ["backend/app", "scripts"],
            "allowed_files": ["README.md", "docs/missing.md"],
        }
        self.policy_path.write_text(json.dumps(listed))
        _, output = self.run_quietly(profiles.preview, self.root, self.policy_path)
        self.assertFalse((self.exporter / ".local").exists())
        self.assertEqual(output.split("\n\n")[0].splitlines(), ["README.md", "backend/app/main.py"])
        for line in (
            "2 files exposed",
            "  backend/app/: 1 files",
            "  scripts/: 0 files (nothing readable)",
            "  listed files: 1 of 2",
            "  listed but not readable: docs/missing.md",
            "Top-level entries with nothing exposed: data/, notes/",
            "allowed_refs: none (branch tools are disabled)",
        ):
            self.assertIn(line + "\n", output)
        self.assertNotIn("SYNTHETIC_EXCLUDED", output)

    def test_project_names_resolve_only_to_prepared_profiles(self):
        with patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(self.exporter / ".local")}):
            for name in ("../launch-test", "launch-test/../x", "", "a" * 65):
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Invalid project name"):
                    profiles.named_profile(name)
            with self.assertRaisesRegex(RuntimeError, "run prepare first"):
                profiles.named_profile("launch-test")
        profile, _ = self.run_quietly(profiles.prepare, self.root, self.policy_path)
        with patch.dict(os.environ, {"PROJECT_EXPLORER_HOME": str(self.exporter / ".local")}):
            self.assertEqual(profiles.named_profile("launch-test"), profile)

    def test_check_local_reads_the_first_file_that_has_text(self):
        async def read(path):
            calls.append(path)
            if path in ("README.md", "src/empty.py"):
                # What read_project_file answers for an empty file.
                return True, {}
            return False, {"content": f"1: text of {path}"}

        calls = []
        found = asyncio.run(serving.first_file_with_text(read, ["src/empty.py", "src/app.py", "README.md"]))
        self.assertEqual(found[0], "src/app.py")
        # README.md is tried first, then the tree's order; the search stops at the first file with text.
        self.assertEqual(calls, ["README.md", "src/empty.py", "src/app.py"])
        self.assertIsNone(asyncio.run(serving.first_file_with_text(read, ["README.md"])))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Requires POSIX FIFOs")
    def test_fifo_cannot_block_preflight(self):
        path = self.base / "pipe.py"
        os.mkfifo(path)
        with self.assertRaisesRegex(RuntimeError, "regular file"):
            preflight.regular_bytes(path)


FAKE_NGROK = """\
import json, os, sys, time
with open(os.environ['FAKE_NGROK_ARGS'], 'w') as output:
    json.dump(sys.argv[1:], output)
url = sys.argv[sys.argv.index('--url') + 1]
mode = os.environ['FAKE_NGROK']
print(json.dumps({'lvl': 'info', 'msg': 'tunnel session started'}), flush=True)
if mode == 'busy':
    print("ERROR:  failed to start tunnel: The endpoint '" + url + "' is already online.", file=sys.stderr)
    print('ERROR:  ERR_NGROK_334', file=sys.stderr, flush=True)
    sys.exit(1)
started = url if mode == 'ok' else 'https://somewhere-else.example'
print(json.dumps({'lvl': 'info', 'msg': 'started tunnel', 'url': started}), flush=True)
time.sleep(60)
"""


class NgrokTunnelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.executable = self.base / "ngrok"
        self.executable.write_text(f"#!{sys.executable}\n" + FAKE_NGROK)
        self.executable.chmod(0o755)
        self.arguments = self.base / "arguments.json"
        self.server = SimpleNamespace(started=False, should_exit=False)
        self.output = io.StringIO()

    def tunnel(self, mode):
        environment = patch.dict(os.environ, {"FAKE_NGROK": mode, "FAKE_NGROK_ARGS": str(self.arguments)})
        environment.start()
        self.addCleanup(environment.stop)
        stdout = patch("sys.stdout", new=self.output)
        stdout.start()
        self.addCleanup(stdout.stop)
        return ngrok.NgrokTunnel("https://mcp.example/mcp", 8788, self.server, str(self.executable))

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.02)

    def test_ngrok_starts_after_the_server_and_stops_with_it(self):
        previous = signal.getsignal(signal.SIGTERM)
        with self.tunnel("ok") as tunnel:
            time.sleep(0.3)
            self.assertIsNone(tunnel.process)
            self.server.started = True
            self.wait_for(lambda: "Public MCP URL" in self.output.getvalue())
            process = tunnel.process
        self.assertIsNotNone(process.poll())
        self.assertEqual(self.output.getvalue(), "Public MCP URL: https://mcp.example/mcp\n")
        self.assertEqual(
            json.loads(self.arguments.read_text()),
            ["http", "127.0.0.1:8788", "--url", "https://mcp.example", "--log", "stdout", "--log-format", "json"],
        )
        self.assertIsNone(tunnel.failure)
        self.assertFalse(self.server.should_exit)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_a_server_that_never_starts_never_opens_the_public_url(self):
        with self.tunnel("ok") as tunnel:
            time.sleep(0.2)
        self.assertIsNone(tunnel.process)
        self.assertFalse(self.arguments.exists())

    def test_ngrok_failing_stops_the_server_with_its_reason(self):
        with self.tunnel("busy") as tunnel:
            self.server.started = True
            self.wait_for(lambda: self.server.should_exit)
        self.assertIn("The endpoint 'https://mcp.example' is already online.", tunnel.failure)
        self.assertIn("Another ngrok agent already serves this URL", tunnel.failure)
        self.assertNotIn("tunnel session started", tunnel.failure)

    def test_a_different_public_url_stops_the_server(self):
        with self.tunnel("other-url") as tunnel:
            self.server.started = True
            self.wait_for(lambda: self.server.should_exit)
        self.assertEqual(tunnel.failure, "ngrok opened https://somewhere-else.example instead of https://mcp.example")
        self.assertNotIn("Public MCP URL", self.output.getvalue())

    def test_ngrok_ending_with_the_server_is_not_a_failure(self):
        with self.tunnel("ok") as tunnel:
            self.server.started = True
            self.wait_for(lambda: "Public MCP URL" in self.output.getvalue())
            # Ctrl-C reaches both: the server begins to stop and ngrok exits.
            self.server.should_exit = True
            tunnel.process.terminate()
            tunnel.thread.join(timeout=5)
        self.assertIsNone(tunnel.failure)

    def test_ngrok_option_is_checked_before_any_backend(self):
        profile = self.base / "profile.json"
        profile.write_text(json.dumps(CONNECTION))
        with patch.object(serving.shutil, "which", return_value=None), patch.object(serving, "load_backend") as backend:
            with self.assertRaisesRegex(RuntimeError, "ngrok is not installed"):
                serving.serve([profile], 8788, ngrok=True)
        backend.assert_not_called()


class LocalOptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name) / "config.json"
        self.profile.write_text(json.dumps({"version": 1, "name": "api", **CONNECTION}))

    def refused(self, start, error=RuntimeError):
        """The error start() raises; nothing may be loaded, mounted or served first."""
        with (
            patch.object(serving, "load_backend") as backend,
            patch.object(serving, "create_app") as app,
            patch.object(serving.shutil, "which") as which,
        ):
            with self.assertRaises(error) as raised:
                start()
        backend.assert_not_called()
        app.assert_not_called()
        which.assert_not_called()
        return str(raised.exception)

    def main(self, *arguments):
        return cli.main([*arguments, "--profile", str(self.profile)])

    def test_local_with_ngrok_is_refused_before_any_container(self):
        self.assertEqual(
            self.refused(lambda: self.main("serve", "--local", "--ngrok", "--port", "8791")), serving.LOCAL_WITH_NGROK
        )
        self.assertEqual(
            self.refused(lambda: serving.serve([self.profile], 8791, ngrok=True, local=True)), serving.LOCAL_WITH_NGROK
        )

    def test_flags_cannot_be_abbreviated(self):
        with patch("sys.stderr", new=io.StringIO()):
            self.refused(lambda: self.main("serve", "--loc", "--po", "8791"), error=SystemExit)

    def test_local_needs_its_own_port(self):
        self.assertIn("--local requires --port", self.refused(lambda: self.main("serve", "--local")))
        for port in (8787, 8788):
            with self.subTest(port=port):
                self.assertIn(
                    f"cannot use port {port}",
                    self.refused(lambda port=port: self.main("serve", "--local", "--port", str(port))),
                )
                self.assertIn(
                    f"cannot use port {port}",
                    self.refused(lambda port=port: serving.serve([self.profile], port, local=True)),
                )
        self.assertIn("1 to 65535", self.refused(lambda: serving.serve([self.profile], 0, local=True)))
        # --local exists only on serve, so the argument parser stops check before anything runs.
        with patch("sys.stderr", new=io.StringIO()):
            self.refused(lambda: self.main("check", "--local"), error=SystemExit)

    def test_oauth_serve_keeps_its_default_port(self):
        with patch.object(cli, "serve") as serve:
            self.main("serve")
        serve.assert_called_once_with([str(self.profile)], 8787, ngrok=False, local=False)


def policy_backend(base, name):
    """What load_backend returns for a synthetic repo, with the server run outside Docker under a policy."""
    root = base / name
    seed_workspace(root)  # src/app.py, README.md, notes.txt and .env
    policy = base / f"{name}-policy.json"
    policy.write_text(
        json.dumps(
            {
                "version": 1,
                "name": name,
                "allowed_directories": ["src"],
                "allowed_files": ["README.md"],
                "allowed_extensions": [".py"],
                "excluded_directories": [],
            }
        )
    )
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PROJECT_ROOT=str(root), PROJECT_POLICY_FILE=str(policy))
    return root, {"name": name}, ([sys.executable, "-P", "-m", "project_explorer.core.server"], environment)


class ServeOverHttpTests(unittest.TestCase):
    """Run serve on a real loopback port, with the backends outside Docker, and call it over HTTP."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.backends = {}

    def project(self, name, connection):
        state = self.base / "projects" / name
        state.mkdir(parents=True)
        profile = state / "config.json"
        profile.write_text(json.dumps({"version": 1, "name": name, **connection}))
        self.backends[profile] = policy_backend(self.base, name)
        return profile

    def serve(self, profiles, check, **options):
        """Call serve, run check(url) once it is up, then stop it; return what serve printed."""
        servers, failures, finished = [], [], threading.Event()

        class Recorded(uvicorn.Server):
            def __init__(self, config):
                super().__init__(config)
                servers.append(self)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        def client():
            try:
                deadline = time.monotonic() + 30
                while not (servers and servers[0].started):
                    if finished.is_set():
                        return
                    self.assertLess(time.monotonic(), deadline, "serve did not start")
                    time.sleep(0.05)
                asyncio.run(asyncio.wait_for(check(f"http://127.0.0.1:{port}"), 30))
            except BaseException as error:
                failures.append(error)
            finally:
                if servers:
                    servers[0].should_exit = True

        output = io.StringIO()
        thread = threading.Thread(target=client)
        with (
            patch.object(serving, "load_backend", side_effect=lambda path: self.backends[path]) as load,
            patch.object(serving.uvicorn, "Server", Recorded),
            patch("sys.stdout", new=output),
        ):
            thread.start()
            try:
                serving.serve(profiles, port, **options)
            finally:
                finished.set()
                thread.join(timeout=40)
        self.assertEqual([call.args[0] for call in load.call_args_list], profiles)
        if failures:
            raise failures[0]
        self.assertTrue(servers and servers[0].started, "serve did not start")
        return output.getvalue(), port

    def assert_local_trace(self, profile):
        self.assertFalse((profile.parent / "trace.jsonl").exists())
        trace = profile.parent / "trace-local.jsonl"
        self.assertEqual(trace.stat().st_mode & 0o777, 0o600)
        self.assertIn("read_project_file", [json.loads(line)["tool"] for line in trace.read_text().splitlines()])

    def test_local_mode_serves_one_project_without_a_token_on_loopback_only(self):
        # The profile has OAuth settings; local mode neither reads nor prints them.
        profile = self.project("api", CONNECTION)
        seen = {}

        async def check(url):
            async with streamable_http_client(url + "/mcp") as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    seen["tools"] = {tool.name for tool in tools}
                    seen["project argument"] = any("project" in tool.input_schema["properties"] for tool in tools)
                    seen["read"] = decode_result(await session.call_tool("read_project_file", {"path": "src/app.py"}))
                    seen["denied"] = {
                        path: decode_result(await session.call_tool("read_project_file", {"path": path}))[0]
                        for path in (".env", "notes.txt", "../outside.py")
                    }
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                initialize = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                }
                accept = {"Accept": "application/json, text/event-stream"}

                async def post(**headers):
                    return (await client.post(url + "/mcp", headers={**accept, **headers}, json=initialize)).status_code

                seen["localhost"] = await post(Host=url.replace("http://127.0.0.1", "localhost"))
                # What a tunnel forwards when it keeps the public Host, as ngrok does.
                seen["public host"] = await post(Host="example.ngrok-free.dev")
                # Any Origin is a web page: ChatGPT's, or one on a local dev server.
                seen["chatgpt origin"] = await post(Origin="https://chatgpt.com")
                seen["local page origin"] = await post(Origin="http://localhost:3000")
                # Accepted, this GET would hold a stream open until the server stops.
                seen["local page stream"] = (
                    await client.get(
                        url + "/mcp", headers={"Accept": "text/event-stream", "Origin": "http://localhost:3000"}
                    )
                ).status_code

        with self.assertLogs("mcp.server.transport_security", "WARNING") as logs:
            output, port = self.serve([profile], check, local=True)
        messages = " ".join(record.getMessage() for record in logs.records)
        for value in ("example.ngrok-free.dev", "https://chatgpt.com", "http://localhost:3000"):
            self.assertIn(value, messages)
        self.assertEqual(seen["tools"], TOOLS)
        self.assertFalse(seen["project argument"])
        failed, data = seen["read"]
        self.assertFalse(failed)
        self.assertIn("demo_needle", data["content"])
        self.assertEqual(seen["denied"], {".env": True, "notes.txt": True, "../outside.py": True})
        self.assertEqual(
            (
                seen["localhost"],
                seen["public host"],
                seen["chatgpt origin"],
                seen["local page origin"],
                seen["local page stream"],
            ),
            (200, 421, 403, 403, 403),
        )
        self.assert_local_trace(profile)
        self.assertIn("Serving: api\n", output)
        self.assertIn(f"Local MCP URL (no authentication): http://127.0.0.1:{port}/mcp\n", output)
        self.assertIn(f"WARNING: port {port} has no authentication", output)
        self.assertIn("Never point ngrok, cloudflared or any other tunnel at it.", output)
        self.assertNotIn("mcp.example", output)

    def test_local_mode_serves_several_projects_whatever_their_oauth_settings(self):
        # One profile has OAuth settings and one has none; served together they need not match.
        profiles = [
            self.project("api", CONNECTION),
            self.project("web", {"public_url": None, "oauth": {"issuer": None}}),
        ]
        seen = {}

        async def check(url):
            async with streamable_http_client(url + "/mcp") as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    seen["tools"] = {tool.name for tool in (await session.list_tools()).tools}
                    seen["projects"] = (await session.call_tool("list_projects", {})).structured_content
                    for project in ("api", "web"):
                        seen[project] = decode_result(
                            await session.call_tool("read_project_file", {"project": project, "path": "src/app.py"})
                        )
                    seen["denied"] = decode_result(
                        await session.call_tool("read_project_file", {"project": "web", "path": ".env"})
                    )[0]

        output, _ = self.serve(profiles, check, local=True)
        self.assertEqual(seen["tools"], TOOLS | {"list_projects"})
        self.assertEqual(seen["projects"], {"projects": [{"name": "api"}, {"name": "web"}]})
        for project in ("api", "web"):
            failed, data = seen[project]
            self.assertFalse(failed)
            self.assertIn("demo_needle", data["content"])
        self.assertTrue(seen["denied"])
        for profile in profiles:
            self.assert_local_trace(profile)
        self.assertIn("Serving: api, web\n", output)
        self.assertEqual(output.count("Trace: "), 2)

    def test_oauth_serve_still_refuses_a_request_without_a_token(self):
        profile = self.project("api", CONNECTION)
        seen = {}

        async def check(url):
            async with httpx.AsyncClient(trust_env=False) as client:
                seen["health"] = (await client.get(url + "/healthz")).status_code
                denied = await client.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                seen["status"] = denied.status_code
                seen["challenge"] = denied.headers.get("www-authenticate", "")

        output, port = self.serve([profile], check)
        self.assertEqual((seen["health"], seen["status"]), (200, 401))
        self.assertIn("resource_metadata=", seen["challenge"])
        self.assertTrue((profile.parent / "trace.jsonl").exists())
        self.assertFalse((profile.parent / "trace-local.jsonl").exists())
        self.assertIn(f"Protected MCP origin: http://127.0.0.1:{port}/mcp\n", output)
        self.assertIn("Canonical OAuth resource: https://mcp.example/mcp\n", output)
        self.assertNotIn("no authentication", output)


if __name__ == "__main__":
    unittest.main()

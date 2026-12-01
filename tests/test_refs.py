import asyncio
import json
import os
import unittest
from unittest.mock import patch

from helpers import RepositoryTestCase
from project_explorer.core import refs, server, tools
from project_explorer.core.policy import ProjectPolicy

# The SDK logs tool failures here: anticipated ones at INFO, crashes at ERROR with a traceback.
SDK_LOGGER = "mcp.server.mcpserver.server"

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


def policy(refs=("main", "agent/*")):
    value = {
        "version": 1,
        "name": "refs-test",
        "allowed_directories": ["src"],
        "allowed_files": ["README.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
    }
    if refs is not None:
        value["allowed_refs"] = list(refs) if isinstance(refs, tuple) else refs
    return ProjectPolicy.from_dict(value)


class ProjectRefsTests(RepositoryTestCase):
    def setUp(self):
        self.make_repository()

        self.write("README.md", "# demo\n")
        self.write("src/app.py", "".join(f"line_{n} = {n}\n" for n in range(1, 451)))
        self.write("src/old.py", "print('old')\n")
        os.symlink("app.py", self.root / "src/link.py")
        self.main_commit = self.commit("Initial commit")

        self.git("switch", "-qc", "agent/feature")
        self.write("src/app.py", "line_1 = 'changed'\n" + "".join(f"line_{n} = {n}\n" for n in range(2, 451)))
        self.write("src/new.py", "print('new')\n")
        self.write("src/data/hidden.py", "print('excluded directory')\n")
        (self.root / "src/old.py").unlink()
        os.symlink("new.py", self.root / "src/alias.py")
        self.feature_commit = self.commit("Add new module\n\nLonger body explaining the change.")

        self.git("switch", "-qc", "agent/leak", "main")
        self.write("src/leak.py", f"KEY = '{FAKE_KEY}'\n")
        self.commit(f"Add key {FAKE_KEY}")

        self.git("switch", "-qc", "other", "main")
        self.write("src/other.py", "print('not allowed')\n")
        self.other_commit = self.commit("Unlisted branch")

        self.git("switch", "-q", "main")

        self.refs = refs
        self.use_policy(policy())

    def test_tools_are_disabled_without_allowed_refs(self):
        for value in (None, policy(refs=None), policy(refs=())):
            self.use_policy(value)
            calls = (
                lambda: self.refs.list_git_refs_data(),
                lambda: self.refs.get_git_log_data("main"),
                lambda: self.refs.compare_git_refs_data("main"),
                lambda: self.refs.get_git_ref_diff_data("main", "src/app.py"),
                lambda: self.refs.read_file_at_ref_data("main", "src/app.py"),
            )
            for call in calls:
                with self.subTest(policy=value), self.assertRaisesRegex(PermissionError, "No Git refs"):
                    call()

    def test_list_refs_shows_only_allowed_branches(self):
        result = self.refs.list_git_refs_data()

        self.assertEqual(result["head"]["branch"], "main")
        self.assertEqual(result["head"]["commit"], self.main_commit)
        by_name = {ref["name"]: ref for ref in result["refs"]}
        self.assertEqual(set(by_name), {"main", "agent/feature", "agent/leak"})
        self.assertEqual((by_name["agent/feature"]["ahead_of_head"], by_name["agent/feature"]["behind_head"]), (1, 0))
        self.assertEqual(by_name["agent/leak"]["subject"], self.refs.WITHHELD)
        self.assertFalse(result["truncated"])

    def test_read_at_branch_then_continue_by_commit(self):
        first = self.refs.read_file_at_ref_data("agent/feature", "src/app.py")

        self.assertEqual(first["commit"], self.feature_commit)
        self.assertEqual((first["start_line"], first["end_line"], first["total_lines"]), (1, 400, 450))
        self.assertTrue(first["has_more"])
        self.assertTrue(first["content"].startswith("1: line_1 = 'changed'"))

        rest = self.refs.read_file_at_ref_data(first["commit"], "src/app.py", 401, 800)
        self.assertEqual((rest["end_line"], rest["has_more"]), (450, False))

        # The working tree is on main, so it still has the original file.
        self.assertTrue(self.refs.read_file_at_ref_data("HEAD", "src/app.py", 1, 1)["content"].endswith("line_1 = 1"))

    def test_end_line_may_be_omitted(self):
        rest = self.refs.read_file_at_ref_data(self.feature_commit, "src/app.py", 401)
        self.assertEqual((rest["start_line"], rest["end_line"], rest["has_more"]), (401, 450, False))
        self.assertTrue(rest["content"].startswith("401: line_401 = 401"))
        self.assertEqual(
            self.refs.read_file_at_ref_data("main", "src/app.py", 401, None),
            self.refs.read_file_at_ref_data("main", "src/app.py", 401, 800),
        )
        for start, end in ((401, 400), (1, 401), (0, None), (True, None), ("401", None)):
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, "Invalid line range"):
                self.refs.read_file_at_ref_data("main", "src/app.py", start, end)

    def test_server_tools_accept_start_line_alone(self):
        for name, arguments in (
            ("read_project_file", {"path": "src/app.py"}),
            ("read_file_at_ref", {"ref": "agent/feature", "path": "src/app.py"}),
        ):
            for extra in ({}, {"end_line": None}):
                with self.subTest(tool=name, extra=extra):
                    result = asyncio.run(server.mcp.call_tool(name, {**arguments, "start_line": 401, **extra}))
                    data = json.loads(result.content[0].text)
                    self.assertFalse(result.is_error)
                    self.assertEqual((data["start_line"], data["end_line"], data["has_more"]), (401, 450, False))
            with self.subTest(tool=name, end_line=400):
                with self.assertRaises(Exception) as caught:
                    asyncio.run(server.mcp.call_tool(name, {**arguments, "start_line": 401, "end_line": 400}))
                self.assertEqual(str(caught.exception.__cause__), "Invalid line range")

    def call_as_client(self, name, arguments):
        """What a connected client, and so the model, receives from one tool call."""
        from mcp import Client

        async def call():
            async with Client(server.mcp) as client:
                return await client.call_tool(name, arguments)

        return asyncio.run(call())

    def test_the_model_reads_why_a_call_failed(self):
        cases = (
            (
                "read_file_at_ref",
                {"ref": "agent/gone", "path": "src/app.py"},
                "Ref not found; call list_git_refs for usable names",
            ),
            (
                "read_file_at_ref",
                {"ref": "other", "path": "src/app.py"},
                "Ref not allowed; use HEAD, an allowed branch from list_git_refs, or a full commit SHA",
            ),
            (
                "read_file_at_ref",
                {"ref": "main", "path": "src/app.py", "start_line": 401, "end_line": 400},
                "Invalid line range",
            ),
            ("search_project", {"query": "line", "path": "src/app.py", "ref": "main"}, "Path is not a directory"),
            ("search_project", {"query": "line", "path": "src/app.py"}, "Path is not a directory"),
            ("get_project_tree", {"max_depth": 4}, "max_depth must be between 1 and 3"),
            ("read_project_file", {"path": "../outside.py"}, "Path traversal denied"),
            (
                "read_file_at_ref",
                {"ref": "agent/leak", "path": "src/leak.py"},
                "File contains a secret-like value (aws-access-id, line 1); not returned",
            ),
        )
        for name, arguments, reason in cases:
            with self.subTest(tool=name, arguments=arguments), self.assertLogs(SDK_LOGGER, "INFO") as logs:
                result = self.call_as_client(name, arguments)
                self.assertTrue(result.is_error)
                # Logged as an anticipated failure, not as a crash with a traceback.
                self.assertEqual([record.levelname for record in logs.records], ["INFO"])
                self.assertEqual(result.content[0].text, f"Error executing tool {name}: {reason}")

    def test_errors_not_written_by_the_project_stay_hidden(self):
        # The operating system's own error names the absolute path it failed on.
        with self.assertLogs(SDK_LOGGER, "ERROR"):
            result = self.call_as_client("list_directory", {"path": "src/missing"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, "Error executing tool list_directory")

        hidden = (
            RuntimeError(f"git failed in {self.root}"),
            PermissionError(13, "Permission denied", str(self.root / "src/app.py")),
            TimeoutError(110, "Connection timed out"),
            FileNotFoundError("No such file"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            ValueError(f"Bad value {FAKE_KEY}"),
            ValueError("x" * (server.MAX_ERROR_CHARS + 1)),
            ValueError(""),
            KeyError("ref"),
        )
        for error in hidden:
            with (
                self.subTest(error=repr(error)),
                self.assertLogs(SDK_LOGGER, "ERROR"),
                patch.object(tools, "list_git_refs_data", side_effect=error),
            ):
                result = self.call_as_client("list_git_refs", {})
                self.assertTrue(result.is_error)
                self.assertEqual(result.content[0].text, "Error executing tool list_git_refs")

    def test_refs_outside_policy_or_with_revision_syntax_are_denied(self):
        for ref in (
            "other",
            "main~1",
            "main^",
            "agent/feature..main",
            "main@{1}",
            "-n",
            "--all",
            "refs/heads/other",
            self.other_commit,
            self.other_commit[:12],
            "agent/x/y",
            "",
        ):
            with self.subTest(ref=ref), self.assertRaises((PermissionError, ValueError)):
                self.refs.read_file_at_ref_data(ref, "src/app.py")

    def test_history_commits_are_allowed(self):
        # The initial commit is an ancestor of HEAD, so it may be read by SHA.
        result = self.refs.read_file_at_ref_data(self.main_commit.upper(), "src/old.py")
        self.assertEqual(result["content"], "1: print('old')")

    def test_paths_follow_the_policy_and_regular_file_rules(self):
        cases = {
            ("agent/feature", "src/data/hidden.py"): PermissionError,
            ("agent/feature", "src/alias.py"): PermissionError,
            ("main", "src/link.py"): PermissionError,
            ("main", "../outside.py"): PermissionError,
            ("main", "src/./app.py"): ValueError,
            ("main", "src/missing.py"): ValueError,
            ("main", "src"): PermissionError,
            ("agent/feature", ".git/config"): PermissionError,
        }
        for (ref, path), error in cases.items():
            with self.subTest(path=path), self.assertRaises(error):
                self.refs.read_file_at_ref_data(ref, path)

    def test_secret_like_content_is_never_returned(self):
        with self.assertRaisesRegex(PermissionError, r"aws-access-id, line 1"):
            self.refs.read_file_at_ref_data("agent/leak", "src/leak.py")
        with self.assertRaisesRegex(PermissionError, "aws-access-id"):
            self.refs.get_git_ref_diff_data("agent/leak", "src/leak.py")

        log = self.refs.get_git_log_data("agent/leak", base="main")
        self.assertEqual(
            [(c["subject"], c["body"]) for c in log["commits"]], [(self.refs.WITHHELD, self.refs.WITHHELD)]
        )

    def test_compare_lists_authorized_regular_files(self):
        result = self.refs.compare_git_refs_data("agent/feature")

        self.assertEqual(result["merge_base"], self.main_commit)
        files = {item["path"]: item for item in result["files"]}
        self.assertEqual(set(files), {"src/app.py", "src/new.py", "src/old.py"})
        self.assertEqual(files["src/new.py"]["status"], "A")
        self.assertEqual(files["src/old.py"]["status"], "D")
        self.assertEqual((files["src/app.py"]["additions"], files["src/app.py"]["deletions"]), (1, 1))
        # src/data/hidden.py (excluded directory) and src/alias.py (symlink) are counted, not named.
        self.assertEqual(result["filtered_count"], 2)

    def test_ref_diff_and_log(self):
        diff = self.refs.get_git_ref_diff_data("agent/feature", "src/app.py")
        self.assertIn("-line_1 = 1", diff["diff"])
        self.assertIn("+line_1 = 'changed'", diff["diff"])
        self.assertFalse(diff["truncated"])

        deleted = self.refs.get_git_ref_diff_data("agent/feature", "src/old.py")
        self.assertIn("-print('old')", deleted["diff"])
        with self.assertRaises(PermissionError):
            self.refs.get_git_ref_diff_data("agent/feature", "src/alias.py")

        log = self.refs.get_git_log_data("agent/feature", base="HEAD")
        self.assertEqual([c["commit"] for c in log["commits"]], [self.feature_commit])
        self.assertEqual(log["commits"][0]["body"], "Longer body explaining the change.")
        self.assertEqual(log["commits"][0]["parents"], [self.main_commit])
        self.assertFalse(log["truncated"])

        full = self.refs.get_git_log_data("agent/feature", limit=1)
        self.assertEqual(len(full["commits"]), 1)
        self.assertTrue(full["truncated"])
        for limit in (0, 51, True, "5"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.refs.get_git_log_data("main", limit=limit)


class AllowedRefsPolicyTests(unittest.TestCase):
    def test_star_matches_one_segment(self):
        value = policy(refs=("main", "agent/*", "stage-*"))
        for name in ("main", "agent/feature", "stage-1-mvp"):
            self.assertTrue(value.allows_ref(name), name)
        for name in ("agent/a/b", "agent/", "mainline", "HEAD", "other", "refs/heads/main"):
            self.assertFalse(value.allows_ref(name), name)

    def test_invalid_patterns_are_rejected(self):
        for patterns in (
            ["refs/heads/main"],
            ["-main"],
            ["a..b"],
            ["HEAD"],
            ["a/"],
            [".hidden"],
            ["x.lock"],
            ["a@{1}"],
            ["a b"],
            ["a//b"],
            "main",
            ["x"] * 33,
        ):
            with self.subTest(patterns=patterns), self.assertRaises(ValueError):
                policy(refs=patterns)

    def test_old_policies_without_allowed_refs_stay_valid(self):
        self.assertEqual(policy(refs=None).refs, ())


if __name__ == "__main__":
    unittest.main()

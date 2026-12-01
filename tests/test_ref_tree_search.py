import json
import os
import unittest
from unittest.mock import patch

from helpers import RepositoryTestCase
from project_explorer.core import files, refs, search, tools
from project_explorer.core.policy import ProjectPolicy

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


def policy(refs=("main", "agent/*")):
    value = {
        "version": 1,
        "name": "ref-tree-search-test",
        "allowed_directories": ["src", "lib/core"],
        "allowed_files": ["README.md", "docs/guide.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
    }
    if refs is not None:
        value["allowed_refs"] = list(refs)
    return ProjectPolicy.from_dict(value)


# Committed on main, and hidden by the policy, the global rules, or as a symlink.
HIDDEN = {
    "src/data",
    "src/data/hidden.py",
    "src/.cache",
    "src/.cache/c.py",
    "src/node_modules",
    "src/node_modules/m.py",
    "src/notes.txt",
    "src/secrets.py",
    "src/link.py",
    "lib/top.py",
    "lib/other",
    "lib/other/o.py",
    "docs/other.md",
}


class RefTreeSearchTests(RepositoryTestCase):
    def setUp(self):
        self.make_repository()

        for path, text in {
            "README.md": "# demo needle\n",
            "src/app.py": "def app():\n    return 'needle'\n",
            "src/B.py": "b = 'needle'\n",
            "src/util.py": "import os\nNEEDLE = 1\n",
            "src/Zeta/z.py": "z = 'needle'\n",
            "src/pkg/mod.py": "from src import util  # needle\n",
            "src/pkg/deep/x.py": "x = 'Needle'\n",
            "src/pkg/deep/deeper/y.py": "y = 'needle'\n",
            "src/data/hidden.py": "hidden = 'needle'\n",
            "src/.cache/c.py": "hidden = 'needle'\n",
            "src/node_modules/m.py": "hidden = 'needle'\n",
            "src/notes.txt": "hidden needle\n",
            "src/secrets.py": "hidden = 'needle'\n",
            "lib/core/c.py": "core = 'needle'\n",
            "lib/top.py": "hidden = 'needle'\n",
            "lib/other/o.py": "hidden = 'needle'\n",
            "docs/guide.md": "Guide needle\n",
            "docs/other.md": "hidden needle\n",
        }.items():
            self.write(path, text)
        os.symlink("app.py", self.root / "src/link.py")
        self.main_commit = self.commit("Initial commit")

        self.git("switch", "-qc", "agent/feature")
        self.write("src/feature.py", "FEATURE_ONLY = 'needle'\n")
        self.write("src/leaky.py", f"KEY = '{FAKE_KEY}'  # FEATURE_ONLY\nsafe = 'FEATURE_ONLY'\n")
        self.write("src/data/agent.py", "FEATURE_ONLY = 'excluded directory'\n")
        self.write("src/big.py", "x = 1\n" + "#" * 70_000 + "\nFEATURE_ONLY = 'too big'\n")
        self.write("src/bin.py", b"FEATURE_ONLY\x00binary\n")
        self.write("src/latin.py", b"FEATURE_ONLY = '\xff'\n")
        os.symlink("feature.py", self.root / "src/alias.py")
        self.git("add", "--all")
        # A submodule entry without a checkout: Git keeps it as a 160000 gitlink.
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.main_commit},src/vendored")
        self.feature_commit = self.commit("Add feature", stage=False)

        self.git("switch", "-qc", "other", "main")
        self.write("src/other.py", "FEATURE_ONLY = 'not allowed'\n")
        self.other_commit = self.commit("Unlisted branch")
        self.git("switch", "-q", "main")

        self.files = files
        self.refs = refs
        self.search = search
        self.tools = tools
        self.use_policy(policy())

    def paths(self, result):
        return [entry["path"] for entry in result["entries"]]

    def test_tree_at_head_matches_the_working_tree(self):
        for path in (".", "src", "./src", "src/", "src/pkg", "lib", "docs"):
            for depth in (1, 2, 3):
                with self.subTest(path=path, max_depth=depth):
                    working = self.tools.get_project_tree(path, depth)
                    at_head = self.tools.get_project_tree(path, depth, ref="HEAD")
                    self.assertEqual(at_head["entries"], working["entries"])
                    self.assertEqual(at_head["truncated"], working["truncated"])
                    self.assertEqual(
                        (at_head["ref"], at_head["commit"], at_head["path"], at_head["max_depth"]),
                        ("HEAD", self.main_commit, path, depth),
                    )

        entries = self.tools.get_project_tree(".", 3, ref="HEAD")["entries"]
        # Parents of allowed directories and files are shown, as in the working tree.
        self.assertTrue(
            {"lib", "lib/core", "lib/core/c.py", "docs", "docs/guide.md"} <= set(self.paths({"entries": entries}))
        )
        self.assertIn({"path": "src/pkg/mod.py", "type": "file", "depth": 3}, entries)
        self.assertEqual(
            self.paths(self.tools.get_project_tree("src", 1, ref="HEAD")),
            ["src/pkg", "src/Zeta", "src/app.py", "src/B.py", "src/util.py"],
        )

    def test_search_at_head_matches_the_working_tree(self):
        for query in ("needle", "NEEDLE", "def app", "import", "app.py", "absent-value"):
            with self.subTest(query=query):
                working = self.tools.search_project(query)
                at_head = self.tools.search_project(query, ref="HEAD")
                self.assertEqual({key: at_head[key] for key in working}, working)
                self.assertEqual((at_head["ref"], at_head["commit"]), ("HEAD", self.main_commit))
        self.assertEqual(len(self.tools.search_project("needle", ref="HEAD")["matches"]), 10)

    def test_branch_only_file_is_listed_and_searched_at_that_branch(self):
        at_branch = self.tools.get_project_tree("src", 1, ref="agent/feature")
        self.assertEqual(at_branch["commit"], self.feature_commit)
        self.assertIn({"path": "src/feature.py", "type": "file", "depth": 1}, at_branch["entries"])
        for result in (self.tools.get_project_tree("src", 1, ref="HEAD"), self.tools.get_project_tree("src", 1)):
            self.assertNotIn("src/feature.py", self.paths(result))

        found = self.tools.search_project("feature_only", ref="agent/feature")
        self.assertEqual(found["commit"], self.feature_commit)
        self.assertEqual(
            found["matches"][0], {"path": "src/feature.py", "line": 1, "content": "FEATURE_ONLY = 'needle'"}
        )
        for result in (
            self.tools.search_project("FEATURE_ONLY", ref="main"),
            self.tools.search_project("FEATURE_ONLY"),
        ):
            self.assertEqual(result["matches"], [])

        # A full SHA from an allowed branch's history works like the branch name.
        self.assertEqual(
            self.tools.search_project("feature_only", ref=self.feature_commit.upper())["matches"], found["matches"]
        )

    def test_secret_like_match_line_is_withheld_at_ref(self):
        result = self.tools.search_project("FEATURE_ONLY", ref="agent/feature")
        self.assertEqual(
            [match for match in result["matches"] if match["path"] == "src/leaky.py"],
            [
                {"path": "src/leaky.py", "line": 1, "content": self.refs.WITHHELD},
                {"path": "src/leaky.py", "line": 2, "content": "safe = 'FEATURE_ONLY'"},
            ],
        )
        self.assertNotIn(FAKE_KEY, json.dumps(result))
        self.assertNotIn(FAKE_KEY, json.dumps(self.tools.search_project("AKIA", ref="agent/feature")))

    def test_excluded_paths_symlinks_and_submodules_never_appear(self):
        # Git lists them, so the filtering is ours.
        self.assertEqual(self.refs._tree_entry(self.feature_commit, "src/alias.py")[0], "120000")
        self.assertEqual(self.refs._tree_entry(self.feature_commit, "src/vendored")[0], "160000")

        hidden = HIDDEN | {"src/data/agent.py", "src/alias.py", "src/vendored"}
        for ref in ("HEAD", "agent/feature"):
            with self.subTest(ref=ref):
                self.assertFalse(hidden & set(self.paths(self.tools.get_project_tree(".", 3, ref=ref))))
                matched = {match["path"] for match in self.tools.search_project("needle", ref=ref)["matches"]}
                self.assertTrue(matched)
                self.assertFalse(hidden & matched)
                # Symlink blobs hold their target path; excluded files hold "hidden".
                for query in ("feature.py", "app.py", "hidden"):
                    self.assertEqual(self.tools.search_project(query, ref=ref)["matches"], [])

        cases = {
            "src/data": PermissionError,
            "src/.cache": PermissionError,
            "lib/other": PermissionError,
            "src/alias.py": PermissionError,
            "../outside": PermissionError,
            "/src": PermissionError,
            "src/vendored": ValueError,
            "src/feature.py": ValueError,
            "src/missing": ValueError,
            "": ValueError,
        }
        for path, error in cases.items():
            with self.subTest(path=path), self.assertRaises(error):
                self.tools.get_project_tree(path, ref="agent/feature")

    def test_ref_rejections_match_the_branch_tools(self):
        dangling = self.git("commit-tree", f"{self.main_commit}^{{tree}}", "-m", "Dangling")
        for ref in (
            "other",
            "main~1",
            "main^",
            "--all",
            "-n",
            "refs/heads/main",
            "agent/x/y",
            "",
            self.main_commit[:12],
            self.other_commit,
            dangling,
            42,
        ):
            for tool, call in (
                ("tree", lambda ref=ref: self.tools.get_project_tree(ref=ref)),
                ("search", lambda ref=ref: self.tools.search_project("needle", ref=ref)),
            ):
                with self.subTest(tool=tool, ref=ref), self.assertRaises((PermissionError, ValueError)):
                    call()

        for value in (None, policy(refs=None)):
            self.use_policy(value)
            for call in (
                lambda: self.tools.get_project_tree(ref="HEAD"),
                lambda: self.tools.search_project("needle", ref="HEAD"),
            ):
                with self.subTest(policy=value), self.assertRaisesRegex(PermissionError, "No Git refs"):
                    call()

    def test_tree_limits_and_truncation_at_ref(self):
        self.git("switch", "-qc", "agent/many")
        for number in range(120):
            self.write(f"src/many/f{number:03d}.py", "x = 1\n")
        self.commit("Many files")

        # The working tree is now agent/many, so both views list the same files.
        working = self.tools.get_project_tree(".", 3)
        at_ref = self.tools.get_project_tree(".", 3, ref="agent/many")
        self.assertEqual(len(at_ref["entries"]), 100)
        self.assertTrue(at_ref["truncated"] and working["truncated"])
        self.assertEqual(at_ref["entries"], working["entries"])

        with patch.object(self.files, "MAX_TREE_SCANNED", 3):
            small = self.tools.get_project_tree(".", 3, ref="agent/many")
        # Git lists README.md, docs, lib first; the walk stops at the scan budget.
        self.assertEqual(self.paths(small), ["docs", "lib", "README.md"])
        self.assertTrue(small["truncated"])

        for depth in (0, 4):
            with self.subTest(max_depth=depth), self.assertRaisesRegex(ValueError, "max_depth"):
                self.tools.get_project_tree(".", depth, ref="HEAD")

    def test_ref_results_skip_the_newer_branches_note(self):
        # agent/feature is ahead of HEAD, so the working-tree tree carries the note.
        self.assertIn("newer_branches", self.tools.get_project_tree())
        for ref in ("HEAD", "agent/feature"):
            with self.subTest(ref=ref):
                for result in (self.tools.get_project_tree(ref=ref), self.tools.search_project("needle", ref=ref)):
                    self.assertNotIn("newer_branches", result)
                    self.assertNotIn("note", result)

    def test_search_path_at_parents_of_allowed_roots(self):
        for path, expected in (
            ("lib", [("lib/core/c.py", 1)]),
            ("lib/core", [("lib/core/c.py", 1)]),
            ("docs", [("docs/guide.md", 1)]),
            ("src/pkg/deep", [("src/pkg/deep/deeper/y.py", 1), ("src/pkg/deep/x.py", 1)]),
        ):
            with self.subTest(path=path):
                working = self.tools.search_project("needle", path=path)
                at_head = self.tools.search_project("needle", ref="HEAD", path=path)
                self.assertEqual({key: at_head[key] for key in working}, working)
                self.assertEqual([(match["path"], match["line"]) for match in working["matches"]], expected)
        with self.assertRaises(PermissionError):
            self.tools.search_project("needle", ref="HEAD", path="lib/other")

    def test_search_limits_at_ref(self):
        self.git("switch", "-qc", "agent/limits")
        self.write("src/many_matches.py", "hit\n" * 30)
        self.write("src/long_line.py", "hit " + "y" * 300 + "\n")
        self.commit("Limits")
        self.git("switch", "-q", "main")

        result = self.tools.search_project("hit", ref="agent/limits")
        self.assertEqual(len(result["matches"]), 20)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["matches"][0]["path"], "src/long_line.py")
        self.assertEqual(len(result["matches"][0]["content"]), 200)

        # Candidates are sorted before the cap.
        with patch.object(self.files, "MAX_SEARCH_FILES", 2):
            capped = self.tools.search_project("needle", ref="HEAD")
        self.assertEqual((capped["files_considered"], capped["truncated"]), (2, True))
        self.assertEqual([match["path"] for match in capped["matches"]], ["README.md", "docs/guide.md"])

        # Files over 64 KiB are not candidates; binary and non-UTF-8 ones are not searched.
        found = self.tools.search_project("FEATURE_ONLY", ref="agent/feature")
        self.assertEqual({match["path"] for match in found["matches"]}, {"src/feature.py", "src/leaky.py"})
        main_files = self.tools.search_project("needle", ref="HEAD")["files_considered"]
        self.assertEqual(found["files_considered"], main_files + 4)  # feature, leaky, bin, latin

        with patch.object(self.search, "TIMEOUT_SECONDS", 0), self.assertRaisesRegex(TimeoutError, "timed out"):
            self.tools.search_project("needle", ref="HEAD")
        for query in ("", "  ", "x" * 101, "a\nb", None):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.tools.search_project(query, ref="HEAD")


if __name__ == "__main__":
    unittest.main()

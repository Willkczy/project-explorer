import os
import subprocess
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from helpers import GIT_ENV, use_settings
from project_explorer.core import files, read, refs, search, settings, tools, worktrees
from project_explorer.core import git as gitmod
from project_explorer.core.policy import ProjectPolicy
from project_explorer.launcher import container

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


def policy(allow_worktrees=True, refs=("main", "agent/*")):
    value = {
        "version": 1,
        "name": "worktree-test",
        "allowed_directories": ["src"],
        "allowed_files": ["README.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
        "allowed_refs": list(refs),
    }
    if allow_worktrees is not None:
        value["allow_worktrees"] = allow_worktrees
    return ProjectPolicy.from_dict(value)


class WorktreeTests(unittest.TestCase):
    def git(self, directory, *args):
        return subprocess.run(
            ["git", "-C", str(directory), "-c", "core.hooksPath=/dev/null", *args],
            check=True,
            capture_output=True,
            text=True,
            env=GIT_ENV,
        ).stdout.strip()

    def write(self, directory, path, text):
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git(self.root, "init", "-q", "-b", "main")
        for path, text in {
            "README.md": "# demo\n",
            "src/app.py": "app = 'committed'\n",
            "src/config.py": "config = 1\n",
        }.items():
            self.write(self.root, path, text)
        self.git(self.root, "add", "--all")
        self.git(self.root, "commit", "-qm", "Initial commit")

        # A directory that holds nothing but this repository's worktrees is mounted whole.
        self.workspaces = self.base / "workspaces" / "repo"
        self.agent = self.workspaces / "agent-one"
        self.other = self.workspaces / "other"
        self.elsewhere = self.base / "elsewhere" / "agent-three"
        self.git(self.root, "worktree", "add", "-q", "-b", "agent/one", str(self.agent))
        self.git(self.root, "worktree", "add", "-q", "-b", "other/two", str(self.other))
        self.git(self.root, "worktree", "add", "-q", "-b", "agent/three", str(self.elsewhere))

        # The agent's uncommitted work.
        self.write(self.agent, "src/app.py", "app = 'uncommitted'\n")
        self.write(self.agent, "src/new.py", "needle_uncommitted = 1\n")
        self.write(self.agent, "src/staged.py", "staged = 1\n")
        self.git(self.agent, "add", "src/staged.py")
        self.write(self.agent, "src/leak.py", f"leak_marker = '{FAKE_KEY}'\n")
        self.write(self.agent, "src/config.py", f"config = '{FAKE_KEY}'\n")
        self.write(self.other, "src/app.py", "app = 'other'\n")

        self.files = files
        self.gitmod = gitmod
        self.read = read
        self.refs = refs
        self.worktrees = worktrees
        self.search = search
        self.tools = tools
        self.use_policy(policy())

    def use_policy(self, value):
        # Tests run on the host, so each mount's path here is the host path itself.
        mounts = ((PurePosixPath(self.workspaces), self.workspaces),)
        use_settings(self, self.root, value, mounts)

    def status_paths(self, result):
        return {entry["path"]: entry["status"] for entry in result["entries"]}

    def test_policy_switch_is_a_boolean_that_needs_allowed_refs(self):
        self.assertFalse(policy(allow_worktrees=None).allow_worktrees)
        self.assertTrue(policy().allow_worktrees)
        with self.assertRaises(ValueError):
            policy(allow_worktrees="yes")
        with self.assertRaises(ValueError):
            policy(refs=())

    def test_only_mounted_worktrees_on_allowed_branches_are_readable(self):
        # other/two is not in allowed_refs; agent/three is allowed but not mounted.
        self.assertEqual([worktree.branch for worktree in self.worktrees.allowed_worktrees()], ["agent/one"])

    def test_status_and_diff_show_the_worktrees_uncommitted_changes(self):
        with self.worktrees.selected("agent/one"):
            status = self.gitmod.get_git_status_data()
            diff = self.gitmod.get_git_diff_data("src/app.py")
            staged = self.gitmod.get_git_diff_data("src/staged.py", staged=True)
        self.assertEqual(
            self.status_paths(status),
            {
                "src/app.py": " M",
                "src/config.py": " M",
                "src/leak.py": "??",
                "src/new.py": "??",
                "src/staged.py": "A ",
            },
        )
        self.assertIn("+app = 'uncommitted'", diff["diff"])
        self.assertIn("+staged = 1", staged["diff"])
        # The main working tree is untouched by the worktree's changes.
        self.assertEqual(self.gitmod.get_git_status_data()["entries"], [])

    def test_read_tree_and_search_see_uncommitted_files(self):
        with self.worktrees.selected("agent/one"):
            read = self.read.read_project_file_content("src/new.py")
            paths = {entry["path"] for entry in self.files.get_project_tree_data(".", 2)["entries"]}
            listed = {entry["path"] for entry in self.files.list_directory_data("src")["entries"]}
            found = self.search.search_project_files("needle_uncommitted")
        self.assertEqual(read["content"], "1: needle_uncommitted = 1")
        self.assertIn("src/new.py", paths)
        self.assertIn("src/new.py", listed)
        self.assertEqual([match["path"] for match in found["matches"]], ["src/new.py"])
        self.assertEqual(self.search.search_project_files("needle_uncommitted")["matches"], [])
        with self.assertRaises(FileNotFoundError):
            self.read.read_project_file_content("src/new.py")

    def test_secret_like_values_in_a_worktree_are_not_returned(self):
        with self.worktrees.selected("agent/one"):
            with self.assertRaisesRegex(PermissionError, "secret-like"):
                self.read.read_project_file_content("src/leak.py")
            with self.assertRaisesRegex(PermissionError, "secret-like"):
                self.gitmod.get_git_diff_data("src/config.py")
            found = self.search.search_project_files("leak_marker")
        self.assertEqual([match["content"] for match in found["matches"]], [self.refs.WITHHELD])

    def test_other_branches_and_paths_are_refused(self):
        for branch, error in (
            ("other/two", PermissionError),
            ("agent/three", ValueError),
            ("main", ValueError),
            ("agent/missing", ValueError),
            ("../repo", PermissionError),
            (7, PermissionError),
        ):
            with self.subTest(branch=branch), self.assertRaises(error):
                with self.worktrees.selected(branch):
                    pass
        with self.worktrees.selected("agent/one"):
            with self.assertRaises(PermissionError):
                self.read.read_project_file_content("../../../repo/src/app.py")

    def test_the_switch_off_refuses_every_worktree(self):
        self.use_policy(policy(allow_worktrees=False))
        with self.assertRaisesRegex(PermissionError, "does not share worktrees"):
            with self.worktrees.selected("agent/one"):
                pass
        refs = self.refs.list_git_refs_data()["refs"]
        self.assertFalse(any("worktree" in ref for ref in refs))

    def test_a_directory_that_does_not_point_back_is_not_a_worktree(self):
        worktree_id = next(
            name
            for name in os.listdir(self.root / ".git/worktrees")
            if (self.root / ".git/worktrees" / name / "gitdir").read_text().startswith(str(self.agent))
        )
        decoy = self.workspaces / "decoy"
        self.write(decoy, ".git", "gitdir: /elsewhere/.git/worktrees/someone-else\n")
        (self.root / ".git/worktrees" / worktree_id / "gitdir").write_text(f"{decoy}/.git\n")
        self.assertEqual(self.worktrees.allowed_worktrees(), [])

    def test_list_git_refs_marks_branches_with_a_worktree(self):
        refs = {ref["name"]: ref for ref in self.refs.list_git_refs_data()["refs"]}
        self.assertEqual(refs["agent/one"]["worktree"], {"uncommitted_files": 5})
        self.assertNotIn("worktree", refs["agent/three"])
        self.assertNotIn("worktree", refs["main"])

    def test_server_tools_name_the_worktree_and_keep_ref_separate(self):
        read = self.tools.read_project_file("src/app.py", worktree="agent/one")
        self.assertEqual((read["worktree"], read["content"]), ("agent/one", "1: app = 'uncommitted'"))
        self.assertEqual(self.tools.read_project_file("src/app.py")["content"], "1: app = 'committed'")
        status = self.tools.get_git_status(worktree="agent/one")
        self.assertEqual(status["worktree"], "agent/one")
        self.assertNotIn("newer_branches", status)
        with self.assertRaisesRegex(ValueError, "not both"):
            self.tools.get_project_tree(ref="main", worktree="agent/one")
        with self.assertRaisesRegex(ValueError, "not both"):
            self.tools.search_project("app", ref="main", worktree="agent/one")

    def test_serve_mounts_a_dedicated_directory_whole_and_others_alone(self):
        (self.elsewhere.parent / "notes").mkdir()
        self.assertEqual(
            container.worktree_mounts(self.root),
            [
                [str(self.elsewhere), "/worktrees/0"],
                [str(self.workspaces), "/worktrees/1"],
            ],
        )
        branches = dict(container.linked_worktrees(self.root))
        self.assertEqual(branches[self.agent], "agent/one")
        self.assertEqual(branches[self.elsewhere], "agent/three")

    def test_the_container_mount_list_is_validated(self):
        for raw in (
            '[["relative", "/worktrees/0"]]',
            '[["/host", "/elsewhere/0"]]',
            '[["/host/../x", "/worktrees/0"]]',
            '{"a": 1}',
        ):
            with self.subTest(raw=raw), patch.dict(os.environ, {"PROJECT_WORKTREE_MOUNTS": raw}):
                with self.assertRaises(ValueError):
                    settings.worktree_mounts_from_environment()
        with patch.dict(os.environ, {"PROJECT_WORKTREE_MOUNTS": '[["/host/repo", "/worktrees/0"]]'}):
            self.assertEqual(
                settings.worktree_mounts_from_environment(), ((PurePosixPath("/host/repo"), Path("/worktrees/0")),)
            )


if __name__ == "__main__":
    unittest.main()

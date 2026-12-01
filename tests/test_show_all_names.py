import os
import unittest
from unittest.mock import patch

from helpers import RepositoryTestCase
from project_explorer.core import files, git, read, refs
from project_explorer.core.policy import ProjectPolicy

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


def policy(show_all_names=True):
    value = {
        "version": 1,
        "name": "names-test",
        "allowed_directories": ["src"],
        "allowed_files": ["README.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
        "allowed_refs": ["main", "agent/*"],
    }
    if show_all_names is not None:
        value["show_all_names"] = show_all_names
    return ProjectPolicy.from_dict(value)


# Hidden by name even with show_all_names: excluded_directories, the global
# rules, a secret-like name, a symlink, and a file .gitignore ignores.
HIDDEN = {
    "data",
    "data/resume.md",
    "src/data",
    "src/data/x.py",
    ".env",
    "secrets.md",
    ".cache",
    ".cache/c.py",
    "node_modules",
    "node_modules/m.js",
    f"docs/{FAKE_KEY}.md",
    "docs/link.md",
    "ignored.log",
}


class ShowAllNamesTests(RepositoryTestCase):
    def commit(self, message):
        self.git("add", "--all", "--force", "--", ":(exclude)ignored.log")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.make_repository()

        for path, text in {
            "README.md": "# demo\n",
            ".gitignore": "*.log\n",
            "src/app.py": "app = 1\n",
            "src/notes.txt": "notes\n",
            "docs/ideas.md": "ideas\n",
            "docs/deep/plan.md": "plan\n",
            "data/resume.md": "private\n",
            "src/data/x.py": "private = 1\n",
            ".env": "FAKE=1\n",
            "secrets.md": "private\n",
            ".cache/c.py": "c = 1\n",
            "node_modules/m.js": "m = 1\n",
            f"docs/{FAKE_KEY}.md": "named like a key\n",
        }.items():
            self.write(path, text)
        os.symlink("ideas.md", self.root / "docs/link.md")
        self.main_commit = self.commit("Initial commit")

        self.git("switch", "-qc", "agent/feature")
        self.write("src/app.py", "app = 2\n")
        self.write("src/notes.txt", "notes\nmore\n")
        self.write("docs/ideas.md", "ideas\nmore\nand more\n")
        self.write("data/new.md", "private\n")
        self.feature_commit = self.commit("Change everything")
        self.git("switch", "-q", "main")

        # Uncommitted work in the working tree.
        self.write("src/app.py", "app = 3\n")
        self.write("docs/ideas.md", "ideas, edited\n")
        self.write("docs/new.md", "untracked\n")
        self.write("data/resume.md", "private, edited\n")
        self.write(".env", "FAKE=2\n")
        self.write("ignored.log", "ignored\n")

        self.files = files
        self.gitmod = git
        self.read = read
        self.refs = refs
        self.use_policy(policy())

    def readable(self, entries):
        return {entry["path"]: entry.get("readable") for entry in entries}

    def test_policy_accepts_only_a_boolean_switch(self):
        self.assertFalse(policy(show_all_names=None).show_all_names)
        self.assertTrue(policy().show_all_names)
        for value in ("true", 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ProjectPolicy.from_dict({**self.policy_dict(), "show_all_names": value})

    def policy_dict(self):
        return {
            "version": 1,
            "name": "names-test",
            "allowed_directories": ["src"],
            "allowed_files": ["README.md"],
            "allowed_extensions": [".py"],
            "excluded_directories": [],
        }

    def test_tree_is_unchanged_without_the_switch(self):
        self.use_policy(policy(show_all_names=None))

        result = self.files.get_project_tree_data(".", 3)

        self.assertEqual({entry["path"] for entry in result["entries"]}, {"README.md", "src", "src/app.py"})
        self.assertTrue(all("readable" not in entry for entry in result["entries"]))

    def test_tree_lists_names_and_marks_what_is_readable(self):
        result = self.files.get_project_tree_data(".", 3)
        readable = self.readable(result["entries"])

        self.assertEqual(
            readable,
            {
                "docs": None,
                "src": None,
                "docs/deep": None,
                ".gitignore": False,
                "README.md": True,
                "docs/ideas.md": False,
                "docs/new.md": False,
                "docs/deep/plan.md": False,
                "src/app.py": True,
                "src/notes.txt": False,
            },
        )
        self.assertFalse(HIDDEN & set(readable))
        self.assertNotIn("names_note", result)

    def test_tree_says_so_when_names_cannot_be_listed(self):
        with patch.object(self.files, "_run_git", side_effect=ValueError("Git output exceeds size limit")):
            result = self.files.get_project_tree_data(".", 3)

        self.assertEqual({entry["path"] for entry in result["entries"]}, {"README.md", "src", "src/app.py"})
        self.assertEqual(result["names_note"], self.files.NAMES_UNAVAILABLE)

    def test_tree_can_start_in_a_directory_listed_by_name_only(self):
        result = self.files.get_project_tree_data("docs", 2)

        self.assertEqual(
            self.readable(result["entries"]),
            {
                "docs/deep": None,
                "docs/ideas.md": False,
                "docs/new.md": False,
                "docs/deep/plan.md": False,
            },
        )
        for hidden in ("data", "src/data", ".cache"):
            with self.subTest(path=hidden), self.assertRaises(PermissionError):
                self.files.get_project_tree_data(hidden, 1)

    def test_listed_files_still_cannot_be_read(self):
        for path in ("docs/ideas.md", "src/notes.txt", ".gitignore"):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                self.read.read_project_file_content(path)
        with self.assertRaises(PermissionError):
            self.gitmod.get_git_diff_data("docs/ideas.md")

    def test_list_directory_marks_readable_files(self):
        top = self.files.list_directory_data(".")
        docs = self.files.list_directory_data("docs")

        self.assertEqual(
            self.readable(top["entries"]),
            {
                "docs": None,
                "src": None,
                ".gitignore": False,
                "README.md": True,
            },
        )
        self.assertEqual(
            self.readable(docs["entries"]),
            {
                "docs/deep": None,
                "docs/ideas.md": False,
                "docs/new.md": False,
            },
        )

    def test_status_names_changed_files_it_cannot_show(self):
        result = self.gitmod.get_git_status_data()

        self.assertEqual([(entry["path"], entry["status"]) for entry in result["entries"]], [("src/app.py", " M")])
        self.assertEqual(
            sorted((entry["path"], entry["status"]) for entry in result["unreadable"]),
            [("docs/ideas.md", " M"), ("docs/new.md", "??")],
        )
        self.assertIn("unreadable_note", result)

    def test_status_is_unchanged_without_the_switch(self):
        self.use_policy(policy(show_all_names=False))

        result = self.gitmod.get_git_status_data()

        self.assertEqual([entry["path"] for entry in result["entries"]], ["src/app.py"])
        self.assertNotIn("unreadable", result)

    def test_compare_names_changed_files_outside_the_shared_set(self):
        result = self.refs.compare_git_refs_data("agent/feature", "main")

        self.assertEqual([entry["path"] for entry in result["files"]], ["src/app.py"])
        self.assertEqual(
            {
                entry["path"]: (entry["status"], entry["additions"], entry["deletions"])
                for entry in result["unreadable"]
            },
            {"docs/ideas.md": ("M", 2, 0), "src/notes.txt": ("M", 1, 0)},
        )
        # data/new.md stays hidden by name: only the count shows it.
        self.assertEqual(result["filtered_count"], 1)
        self.assertIn("unreadable_note", result)

    def test_compare_is_unchanged_without_the_switch(self):
        self.use_policy(policy(show_all_names=False))

        result = self.refs.compare_git_refs_data("agent/feature", "main")

        self.assertEqual([entry["path"] for entry in result["files"]], ["src/app.py"])
        self.assertEqual(result["filtered_count"], 3)
        self.assertNotIn("unreadable", result)

    def test_tree_at_ref_lists_names(self):
        result = self.refs.get_project_tree_at_ref_data("agent/feature", ".", 3)
        readable = self.readable(result["entries"])

        self.assertEqual(readable["docs/ideas.md"], False)
        self.assertEqual(readable["src/app.py"], True)
        self.assertNotIn("docs/new.md", readable)
        self.assertFalse((HIDDEN | {"data/new.md"}) & set(readable))

        docs = self.refs.get_project_tree_at_ref_data("agent/feature", "docs", 1)
        self.assertEqual(self.readable(docs["entries"]), {"docs/deep": None, "docs/ideas.md": False})
        with self.assertRaises(PermissionError):
            self.refs.get_project_tree_at_ref_data("agent/feature", "data", 1)


if __name__ == "__main__":
    unittest.main()

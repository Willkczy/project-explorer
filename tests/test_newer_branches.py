import json
import unittest
from unittest.mock import patch

from helpers import GIT_ENV, RepositoryTestCase
from project_explorer.core import refs, tools
from project_explorer.core.policy import ProjectPolicy

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


def policy(refs=("main", "agent/*")):
    value = {
        "version": 1,
        "name": "newer-branches-test",
        "allowed_directories": ["src"],
        "allowed_files": ["README.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
    }
    if refs is not None:
        value["allowed_refs"] = list(refs)
    return ProjectPolicy.from_dict(value)


class NewerBranchesTests(RepositoryTestCase):
    def commit(self, message):
        # Distinct, increasing dates make "newest first" deterministic.
        self.clock += 1
        date = f"2026-01-01T00:{self.clock:02d}:00+00:00"
        (self.root / "src").mkdir(exist_ok=True)
        (self.root / f"src/change_{self.clock}.py").write_text(f"step = {self.clock}\n")
        self.git("add", "--all")
        self.git("commit", "-qm", message, env=dict(GIT_ENV, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))
        return self.git("rev-parse", "HEAD")

    def branch(self, name, start, *messages):
        self.git("switch", "-qc", name, start)
        commits = [self.commit(message) for message in messages]
        self.git("switch", "-q", "main")
        return commits

    def setUp(self):
        self.clock = 0
        self.make_repository()
        (self.root / "README.md").write_text("# demo\n")
        self.commit("Initial commit")

        # agent/old: behind main and nothing of its own, so never flagged.
        self.git("branch", "agent/old")
        self.main_commit = self.commit("Main update")
        self.feature_commits = self.branch("agent/feature", "main", "Feature part 1", "Feature part 2")
        # other: newest and ahead, but not in allowed_refs.
        self.branch("other", "main", "Unlisted work")

        self.refs = refs
        self.tools = tools
        self.use_policy(policy())

    def results(self):
        return {
            "get_git_status": self.tools.get_git_status(),
            "get_project_tree": self.tools.get_project_tree(),
        }

    def assert_not_flagged(self):
        for tool, result in self.results().items():
            with self.subTest(tool=tool):
                self.assertNotIn("newer_branches", result)
                self.assertNotIn("note", result)
                self.assertIn("entries", result)

    def test_ahead_branch_is_flagged_in_status_and_tree(self):
        latest = self.feature_commits[-1]
        date = self.git("log", "-1", "--format=%cI", latest)
        expected = [
            {
                "name": "agent/feature",
                "commit": latest,
                "date": date,
                "subject": "Feature part 2",
                "ahead_of_head": 2,
                "behind_head": 0,
            }
        ]
        note = (
            f"The checked-out branch is not the newest work: agent/feature has 2 commits not in HEAD "
            f"(latest {latest[:7]}, {date}). "
            "Read committed work with compare_git_refs, read_file_at_ref and get_git_log."
        )
        for tool, result in self.results().items():
            with self.subTest(tool=tool):
                self.assertEqual(result["newer_branches"], expected)
                self.assertEqual(result["note"], note)
                self.assertIn("entries", result)
        self.assertIn({"path": "src", "type": "directory", "depth": 1}, self.tools.get_project_tree()["entries"])

    def test_branches_not_ahead_are_omitted(self):
        # agent/old is behind HEAD and main is HEAD itself.
        names = [branch["name"] for branch in self.tools.get_git_status()["newer_branches"]]
        self.assertEqual(names, ["agent/feature"])

        self.use_policy(policy(refs=("main", "agent/old")))
        self.assert_not_flagged()

        # Checking out the newest allowed branch leaves nothing ahead of HEAD.
        self.use_policy(policy())
        self.git("switch", "-q", "agent/feature")
        self.assert_not_flagged()

    def test_no_allowed_refs_adds_nothing(self):
        for value in (None, policy(refs=None), policy(refs=())):
            self.use_policy(value)
            with self.subTest(policy=value):
                self.assertEqual(self.refs.newer_branches_data(), {"branches": [], "total": 0})
                self.assert_not_flagged()

    def test_branches_outside_allowed_refs_never_appear(self):
        self.branch("agent/a/b", "main", "Nested, not matched by agent/*")
        for tool, result in self.results().items():
            with self.subTest(tool=tool):
                names = [branch["name"] for branch in result["newer_branches"]]
                self.assertEqual(names, ["agent/feature"])
                self.assertNotIn("other", result["note"])

        self.use_policy(policy(refs=("main",)))
        self.assert_not_flagged()

    def test_at_most_three_branches_are_shown(self):
        for number in (1, 2, 3):
            self.branch(f"agent/b{number}", "main", f"Work {number}")

        result = self.tools.get_git_status()
        self.assertEqual([branch["name"] for branch in result["newer_branches"]], ["agent/b3", "agent/b2", "agent/b1"])
        self.assertTrue(
            result["note"].startswith(
                "The checked-out branch is not the newest work: agent/b3 has 1 commit not in HEAD"
            )
        )
        self.assertTrue(result["note"].endswith(" Call list_git_refs to see 1 more branch with commits not in HEAD."))
        self.assertEqual(self.refs.newer_branches_data()["total"], 4)

        self.branch("agent/b4", "main", "Work 4")
        for tool, result in self.results().items():
            with self.subTest(tool=tool):
                self.assertEqual(len(result["newer_branches"]), 3)
                self.assertIn("Call list_git_refs to see 2 more branches with commits not in HEAD.", result["note"])

    def test_secret_like_subject_is_withheld(self):
        self.branch("agent/leak", "main", f"Add key {FAKE_KEY}")
        for tool, result in self.results().items():
            with self.subTest(tool=tool):
                leak = result["newer_branches"][0]
                self.assertEqual((leak["name"], leak["subject"]), ("agent/leak", self.refs.WITHHELD))
                self.assertNotIn(FAKE_KEY, json.dumps(result))

    def test_helper_errors_leave_results_unchanged(self):
        for error in (RuntimeError, ValueError, PermissionError, OSError):
            with self.subTest(error=error), patch.object(self.tools, "newer_branches_data", side_effect=error("boom")):
                self.assert_not_flagged()


if __name__ == "__main__":
    unittest.main()

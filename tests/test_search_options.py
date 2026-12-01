import json
import subprocess
import unittest
from unittest.mock import patch

from helpers import RepositoryTestCase
from project_explorer.core import refs, search, tools
from project_explorer.core.policy import ProjectPolicy

# Synthetic, never a real credential: matches the aws-access-id pattern only.
FAKE_KEY = "AKIA" + "Z" * 16


POLICY = ProjectPolicy.from_dict(
    {
        "version": 1,
        "name": "search-options-test",
        "allowed_directories": ["src"],
        "allowed_files": ["README.md"],
        "allowed_extensions": [".py", ".md"],
        "excluded_directories": ["data"],
        "allowed_refs": ["main", "agent/*"],
    }
)


def lines(result):
    return [(match["path"], match["line"]) for match in result["matches"]]


def context(*pairs):
    return [{"line": line, "content": content} for line, content in pairs]


class SearchOptionTests(RepositoryTestCase):
    def setUp(self):
        self.make_repository()

        for path, text in {
            "README.md": "# readme needle\n",
            # Adjacent files whose first or last lines match: context must stay in each file.
            "src/a.py": "hit_top\na2\na3\na4\nhit_bottom\n",
            "src/b.py": "hit_b_top\nb2\nb3\n",
            "src/c.py": "c1\nhit_c",
            "src/d.py": "d_first\nd2\n",
            "src/long.py": "hit_long\n" + "z" * 300 + "\n",
            "src/words.py": "needle\nneedles\nneedle_x\nNEEDLE\nthe needle.\n",
            "src/sub/inner.py": "needle inside\n",
            "src/sub/deeper/more.py": "needle deeper\n",
            "src/data/hidden.py": "needle hit_hidden\n",
        }.items():
            self.write(path, text)
        self.commit("Initial commit")

        self.git("switch", "-qc", "agent/feature")
        self.write("src/ctx.py", f"KEY = '{FAKE_KEY}'\nhit_secret_ctx\nsafe after\n")
        self.write("src/agent_only/x.py", "needle agent only\n")
        self.commit("Agent work")
        self.git("switch", "-q", "main")

        self.refs = refs
        self.search = search
        self.tools = tools
        self.use_policy(POLICY)

    def both(self, query, **options):
        """The working-tree result, checked against the same search at HEAD."""
        working = self.tools.search_project(query, **options)
        at_head = self.tools.search_project(query, ref="HEAD", **options)
        self.assertEqual({key: at_head[key] for key in working}, working)
        return working

    def test_defaults_are_unchanged(self):
        explicit = {"path": ".", "case_sensitive": False, "whole_word": False, "context_lines": 0}
        for query in ("needle", "hit", "NEEDLE"):
            with self.subTest(query=query):
                result = self.both(query)
                self.assertEqual(self.tools.search_project(query, **explicit), result)
                self.assertEqual(set(result), {"query", "matches", "files_considered", "truncated"})
                self.assertTrue(all(set(match) == {"path", "line", "content"} for match in result["matches"]))

        with patch.object(self.search.subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            self.tools.search_project("needle")
            self.tools.search_project("needle", case_sensitive=True, whole_word=True, context_lines=2)
        self.assertEqual(
            [call.args[0] for call in spawn.call_args_list],
            [
                ["rg", "--no-config", "--json", "--fixed-strings", "--ignore-case", "--", "needle", "-"],
                [
                    "rg",
                    "--no-config",
                    "--json",
                    "--fixed-strings",
                    "--case-sensitive",
                    "--word-regexp",
                    "--context=2",
                    "--",
                    "needle",
                    "-",
                ],
            ],
        )

    def test_case_sensitive(self):
        everywhere = [
            ("README.md", 1),
            ("src/sub/deeper/more.py", 1),
            ("src/sub/inner.py", 1),
            *(("src/words.py", line) for line in range(1, 6)),
        ]
        self.assertEqual(lines(self.both("NEEDLE")), everywhere)
        self.assertEqual(lines(self.both("NEEDLE", case_sensitive=True)), [("src/words.py", 4)])
        self.assertEqual(
            lines(self.both("needle", case_sensitive=True)),
            [item for item in everywhere if item != ("src/words.py", 4)],
        )

    def test_whole_word(self):
        # "needles" and "needle_x" do not end at a word boundary.
        self.assertEqual(
            lines(self.both("needle", whole_word=True)),
            [
                ("README.md", 1),
                ("src/sub/deeper/more.py", 1),
                ("src/sub/inner.py", 1),
                ("src/words.py", 1),
                ("src/words.py", 4),
                ("src/words.py", 5),
            ],
        )
        self.assertEqual(
            lines(self.both("needle", whole_word=True, case_sensitive=True))[-2:],
            [("src/words.py", 1), ("src/words.py", 5)],
        )

    def test_path_limits_the_search(self):
        for path in ("src/sub", "./src/sub", "src/sub/"):
            with self.subTest(path=path):
                result = self.both("needle", path=path)
                self.assertEqual(lines(result), [("src/sub/deeper/more.py", 1), ("src/sub/inner.py", 1)])
                self.assertEqual(result["files_considered"], 2)
        self.assertEqual(lines(self.both("needle", path="src/sub/deeper")), [("src/sub/deeper/more.py", 1)])
        self.assertEqual(lines(self.both("hit", path="src")), lines(self.both("hit")))

        cases = {
            "src/words.py": ValueError,
            "src/missing": (ValueError, OSError),
            "": ValueError,
            5: ValueError,
            "src/data": PermissionError,
            ".git": PermissionError,
            "../outside": PermissionError,
        }
        for path, error in cases.items():
            for ref in (None, "HEAD"):
                with self.subTest(path=path, ref=ref), self.assertRaises(error):
                    self.tools.search_project("needle", ref=ref, path=path)

        # At a ref, the directory must exist at that ref.
        self.assertEqual(
            lines(self.tools.search_project("needle", ref="agent/feature", path="src/agent_only")),
            [("src/agent_only/x.py", 1)],
        )
        with self.assertRaises(OSError):
            self.tools.search_project("needle", path="src/agent_only")

    def test_context_never_crosses_files(self):
        self.assertEqual(
            self.both("hit", context_lines=2)["matches"],
            [
                {
                    "path": "src/a.py",
                    "line": 1,
                    "content": "hit_top",
                    "before": [],
                    "after": context((2, "a2"), (3, "a3")),
                },
                {
                    "path": "src/a.py",
                    "line": 5,
                    "content": "hit_bottom",
                    "before": context((3, "a3"), (4, "a4")),
                    "after": [],
                },
                {
                    "path": "src/b.py",
                    "line": 1,
                    "content": "hit_b_top",
                    "before": [],
                    "after": context((2, "b2"), (3, "b3")),
                },
                {"path": "src/c.py", "line": 2, "content": "hit_c", "before": context((1, "c1")), "after": []},
                # Context lines are cut to 200 characters like match lines.
                {
                    "path": "src/long.py",
                    "line": 1,
                    "content": "hit_long",
                    "before": [],
                    "after": context((2, "z" * 200)),
                },
            ],
        )

        widest = self.both("hit", context_lines=3)["matches"]
        self.assertEqual(widest[1]["before"], context((2, "a2"), (3, "a3"), (4, "a4")))
        self.assertEqual(widest[2]["after"], context((2, "b2"), (3, "b3")))
        self.assertTrue(all(len(match["before"]) <= 3 and len(match["after"]) <= 3 for match in widest))

    def test_context_of_the_last_match_survives_the_match_limit(self):
        self.git("switch", "-qc", "agent/many")
        self.write("src/0many.py", "".join(f"hit_{n}\ngap_{n}\n" for n in range(1, 26)))
        self.commit("Many matches")

        result = self.both("hit", context_lines=1)
        self.assertEqual(len(result["matches"]), 20)
        self.assertTrue(result["truncated"])
        self.assertEqual(
            result["matches"][-1],
            {
                "path": "src/0many.py",
                "line": 39,
                "content": "hit_20",
                "before": context((38, "gap_19")),
                "after": context((40, "gap_20")),
            },
        )

    def test_files_past_the_match_limit_are_counted_at_a_ref(self):
        self.git("switch", "-qc", "agent/many")
        self.write("src/0many.py", "hit\n" * 22)
        self.commit("Many matches")
        self.git("switch", "-q", "main")

        result = self.tools.search_project("hit", ref="agent/many", whole_word=False)
        self.assertEqual({match["path"] for match in result["matches"]}, {"src/0many.py"})
        counts = {entry["path"]: (entry["matches"], entry["shown"]) for entry in result["files_with_matches"]}
        self.assertEqual(counts["src/0many.py"], (22, 20))
        # Files that matched only after the cut are still listed, with none shown.
        self.assertEqual(
            {path: counts[path] for path in ("src/a.py", "src/b.py", "src/c.py", "src/long.py")},
            {"src/a.py": (2, 0), "src/b.py": (1, 0), "src/c.py": (1, 0), "src/long.py": (1, 0)},
        )
        self.assertNotIn("src/data/hidden.py", counts)
        self.assertTrue(result["truncated"])

    def test_bad_option_values_are_rejected(self):
        bad = (
            [{"case_sensitive": value} for value in ("true", 1, None)]
            + [{"whole_word": value} for value in (0, "no", None)]
            + [{"context_lines": value} for value in (-1, 4, True, 1.0, "2", None)]
        )
        with (
            patch.object(self.search, "collect_searchable_files") as collect,
            patch.object(self.refs, "_searchable_at_ref") as at_ref,
        ):
            for options in bad:
                for ref in (None, "HEAD"):
                    with self.subTest(options=options, ref=ref), self.assertRaisesRegex(ValueError, "must be"):
                        self.tools.search_project("needle", ref=ref, **options)
        collect.assert_not_called()
        at_ref.assert_not_called()

    def test_options_at_a_ref_and_secret_scanned_context(self):
        result = self.tools.search_project("hit_secret_ctx", ref="agent/feature", context_lines=1)
        self.assertEqual(
            result["matches"],
            [
                {
                    "path": "src/ctx.py",
                    "line": 2,
                    "content": "hit_secret_ctx",
                    "before": context((1, self.refs.WITHHELD)),
                    "after": context((3, "safe after")),
                }
            ],
        )
        self.assertNotIn(FAKE_KEY, json.dumps(result))

        combined = self.tools.search_project(
            "NEEDLE", ref="agent/feature", path="src", case_sensitive=True, whole_word=True, context_lines=1
        )
        self.assertEqual(
            combined["matches"],
            [
                {
                    "path": "src/words.py",
                    "line": 4,
                    "content": "NEEDLE",
                    "before": context((3, "needle_x")),
                    "after": context((5, "the needle.")),
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()

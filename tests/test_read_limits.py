import tempfile
import unittest
from pathlib import Path

from project_explorer.core import read as project_read
from project_explorer.core import settings


class ReadProjectFileLimitTests(unittest.TestCase):
    def read(self, workspace, *args):
        with settings.override(root=workspace, policy=None):
            return project_read, project_read.read_project_file_content("src/big.py", *args)

    def workspace_with(self, tmp, lines):
        workspace = Path(tmp).resolve() / "workspace"
        (workspace / "src").mkdir(parents=True)
        (workspace / "src" / "big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return workspace

    def test_default_range_reads_up_to_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self.workspace_with(tmp, [f"line_{n}" for n in range(1, 451)])
            module, result = self.read(workspace)

        self.assertEqual(module.MAX_LINES, 400)
        self.assertEqual(result["start_line"], 1)
        self.assertEqual(result["end_line"], 400)
        self.assertEqual(result["total_lines"], 450)
        self.assertTrue(result["has_more"])
        self.assertFalse(result["truncated"])
        self.assertTrue(result["content"].endswith("400: line_400"))

    def test_range_larger_than_limit_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self.workspace_with(tmp, ["x"] * 500)
            with self.assertRaisesRegex(ValueError, "Invalid line range"):
                self.read(workspace, 1, 401)
            _, result = self.read(workspace, 101, 500)

        self.assertEqual((result["start_line"], result["end_line"]), (101, 500))
        self.assertFalse(result["has_more"])

    def test_omitted_end_line_reads_up_to_limit_from_start_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self.workspace_with(tmp, [f"line_{n}" for n in range(1, 901)])
            _, middle = self.read(workspace, 401)
            _, explicit_none = self.read(workspace, 401, None)
            _, last = self.read(workspace, 801)

        self.assertEqual((middle["start_line"], middle["end_line"], middle["has_more"]), (401, 800, True))
        self.assertTrue(middle["content"].startswith("401: line_401\n"))
        self.assertTrue(middle["content"].endswith("800: line_800"))
        self.assertEqual(explicit_none, middle)
        self.assertEqual((last["start_line"], last["end_line"], last["has_more"]), (801, 900, False))

    def test_explicit_bad_ranges_still_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self.workspace_with(tmp, ["x"] * 900)
            for start, end in (
                (401, 400),
                (1, 401),
                (401, 801),
                (0, 10),
                (0, None),
                (-1, None),
                (True, None),
                (1, True),
                ("401", None),
                (1, "400"),
                (1.0, None),
                (1, 2.0),
                (None, None),
                (None, 10),
            ):
                with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, "Invalid line range"):
                    self.read(workspace, start, end)
            with self.assertRaisesRegex(ValueError, "Start line exceeds file length"):
                self.read(workspace, 901)

    def test_character_cap_stops_early_and_continuation_reaches_end(self):
        # 300 dense lines of ~190 characters exceed the 40,000-character cap in one call.
        lines = [f"value_{n:03d} = '" + "a" * 175 + "'" for n in range(1, 301)]
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self.workspace_with(tmp, lines)
            module, first = self.read(workspace, 1, 400)

            self.assertLessEqual(len(first["content"]), module.MAX_OUTPUT_CHARS)
            self.assertTrue(first["truncated"])
            self.assertTrue(first["has_more"])
            self.assertLess(first["end_line"], 300)

            seen = first["end_line"]
            calls = 1
            while True:
                _, part = self.read(workspace, seen + 1, seen + 400)
                calls += 1
                self.assertEqual(part["start_line"], seen + 1)
                seen = part["end_line"]
                if not part["has_more"]:
                    break

        self.assertEqual(seen, 300)
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()

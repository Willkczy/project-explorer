import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import use_settings
from project_explorer.core import git as project_git


class GitToolsTests(unittest.TestCase):
    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

        self._git("init", "-q")

        (self.root / "removed_dir").mkdir()

        files = {
            "demo.py": 'def hello():\n    return "original"\n',
            "deleted_staged.py": "print('staged')\n",
            "deleted_unstaged.py": "print('unstaged')\n",
            "removed_dir/gone.py": "print('nested')\n",
            ".env.production": "FAKE_SECRET=TEST_ONLY\n",
        }

        for name, content in files.items():
            (self.root / name).write_text(content)

        self._git("add", "--all")
        self._git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "Initial commit",
        )

        # Staged modification
        (self.root / "demo.py").write_text('def hello():\n    return "staged"\n')
        self._git("add", "demo.py")

        # Unstaged modification
        with (self.root / "demo.py").open("a") as file:
            file.write("\n# unstaged modification\n")

        # Untracked file
        (self.root / "new.py").write_text('print("new")\n')

        # Deleted files
        (self.root / "deleted_unstaged.py").unlink()
        self._git("rm", "-q", "deleted_staged.py")

        (self.root / "removed_dir/gone.py").unlink()
        (self.root / "removed_dir").rmdir()

        (self.root / ".env.production").unlink()

        self.git = project_git
        use_settings(self, self.root)

    def test_git_status(self):
        result = self.git.get_git_status_data()

        entries = {item["path"]: item for item in result["entries"]}

        self.assertEqual(entries["demo.py"]["status"], "MM")
        self.assertEqual(entries["new.py"]["status"], "??")

        self.assertEqual(entries["deleted_staged.py"]["status"], "D ")
        self.assertEqual(entries["deleted_unstaged.py"]["status"], " D")
        self.assertEqual(entries["removed_dir/gone.py"]["status"], " D")

        self.assertNotIn(".env.production", entries)
        self.assertEqual(result["filtered_count"], 1)
        self.assertFalse(result["truncated"])

    def test_staged_diff(self):
        result = self.git.get_git_diff_data("demo.py", staged=True)

        self.assertIn('-    return "original"', result["diff"])
        self.assertIn('+    return "staged"', result["diff"])
        self.assertFalse(result["truncated"])

    def test_unstaged_diff(self):
        result = self.git.get_git_diff_data("demo.py", staged=False)

        self.assertIn("+# unstaged modification", result["diff"])

    def test_real_process_timeout(self):
        import subprocess
        import sys

        marker = self.root / "sleeper_started"
        original_popen = subprocess.Popen
        started = []

        script = f"from pathlib import Path; Path({str(marker)!r}).write_text('started'); import time; time.sleep(30)"

        def start_sleeper(_command, **kwargs):
            process = original_popen(
                [sys.executable, "-c", script],
                **kwargs,
            )
            started.append(process)
            return process

        try:
            with patch.object(
                self.git.subprocess,
                "Popen",
                side_effect=start_sleeper,
            ):
                with patch.object(
                    self.git,
                    "GIT_TIMEOUT_SECONDS",
                    1,
                ):
                    with self.assertRaisesRegex(RuntimeError, "timed out"):
                        self.git._run_git(
                            [
                                "status",
                                "--porcelain=v1",
                                "-z",
                            ]
                        )

            self.assertEqual(len(started), 1)
            self.assertTrue(marker.exists())
            self.assertIsNotNone(started[0].poll())
            self.assertTrue(started[0].stdout.closed)
            self.assertTrue(started[0].stderr.closed)

        finally:
            for process in started:
                if process.poll() is None:
                    process.kill()

                process.wait(timeout=2)

                for stream in (
                    process.stdout,
                    process.stderr,
                ):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_git_timeout(self):
        import gc
        import warnings

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)

            with patch.object(self.git, "GIT_TIMEOUT_SECONDS", 0):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    self.git.get_git_status_data()

            gc.collect()

        resource_warnings = [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)]

        self.assertEqual(resource_warnings, [])

    def test_diff_output_limit(self):
        with patch.object(self.git, "MAX_CAPTURE_BYTES", 64):
            with self.assertRaisesRegex(ValueError, "exceeds size limit"):
                self.git.get_git_diff_data("demo.py", staged=True)

    def test_untracked_diff_is_empty(self):
        result = self.git.get_git_diff_data("new.py")

        self.assertEqual(result["diff"], "")

    def test_diff_rejects_unauthorized_paths(self):
        (self.root / ".env.local").write_text("FAKE_SECRET=TEST_ONLY\n")

        for path in (".env.local", "../demo.py"):
            with self.subTest(path=path):
                with self.assertRaises(PermissionError):
                    self.git.get_git_diff_data(path)

    def test_deleted_parent_symlink_is_rejected(self):
        target = "removed_dir/gone.py"

        # A normal deleted path must be authorized.
        self.assertTrue(self.git._is_allowed_deleted_path(target))

        before = self.git.get_git_status_data()
        before_paths = {item["path"] for item in before["entries"]}
        self.assertIn(target, before_paths)

        # Replace the missing parent with a symlink.
        (self.root / "removed_dir").symlink_to("/etc", target_is_directory=True)

        # The authorization must now reject the path.
        self.assertFalse(self.git._is_allowed_deleted_path(target))

        after = self.git.get_git_status_data()
        after_paths = {item["path"] for item in after["entries"]}

        self.assertNotIn(target, after_paths)
        self.assertIn("demo.py", after_paths)


if __name__ == "__main__":
    unittest.main()

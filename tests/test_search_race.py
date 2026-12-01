import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import use_settings
from project_explorer.core import files, search


class SearchRaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="project-search-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        use_settings(self, self.workspace)
        self.files = files
        self.search = search

    def write(self, path, content):
        destination = self.workspace / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return destination

    def test_directory_rename_after_listing_cannot_leak(self):
        self.write("src/visible.py", "SAFE = True\n")
        self.write(".git/visible.py", "SECRET_CANARY = 'excluded content'\n")
        real_collect = self.search.collect_searchable_files
        swapped = False

        def swap_after_listing(*args):
            nonlocal swapped
            listing = real_collect(*args)
            self.assertIn("src/visible.py", listing["files"])
            self.assertNotIn(".git/visible.py", listing["files"])
            (self.workspace / "src").rename(self.workspace / "src_original")
            (self.workspace / ".git").rename(self.workspace / "src")
            swapped = True
            return listing

        with patch.object(self.search, "collect_searchable_files", side_effect=swap_after_listing):
            result = self.search.search_project_files("SECRET_CANARY")
        self.assertTrue(swapped, "Directory swap did not occur")
        self.assertFalse(
            any("SECRET_CANARY" in match["content"] for match in result["matches"]),
            "Excluded content leaked through search",
        )

    def test_symlink_swap_after_capture_uses_original_bytes(self):
        victim = self.write("src/visible.py", "SAFE = True\n")
        outside = self.base / "outside.py"
        outside.write_text("SECRET_CANARY = True\n")
        real_collect = self.search.collect_searchable_files

        def swap_after_listing(*args):
            listing = real_collect(*args)
            victim.unlink()
            victim.symlink_to(outside)
            return listing

        with patch.object(self.search, "collect_searchable_files", side_effect=swap_after_listing):
            result = self.search.search_project_files("SAFE")
        self.assertEqual(result["matches"], [{"path": "src/visible.py", "line": 1, "content": "SAFE = True"}])

    def test_replacement_during_capture_is_skipped(self):
        victim = self.write("src/visible.py", "SAFE = True\n")
        outside = self.base / "outside.py"
        outside.write_text("SECRET_CANARY = True\n")
        real_read = self.files.read_project_file_bytes

        def replace_before_open(path, *args, **kwargs):
            victim.unlink()
            victim.symlink_to(outside)
            return real_read(path, *args, **kwargs)

        with patch.object(self.files, "read_project_file_bytes", side_effect=replace_before_open):
            result = self.search.search_project_files("SECRET_CANARY")
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["truncated"])

    def test_regular_search_preserves_behavior(self):
        self.write("src/visible.py", "alpha\nneedle here\nomega\n")
        result = self.search.search_project_files("NeEdLe")
        self.assertEqual(result["matches"], [{"path": "src/visible.py", "line": 2, "content": "needle here"}])
        self.assertEqual(result["files_considered"], 1)
        self.assertFalse(result["truncated"])

    def test_file_offsets_crlf_unicode_and_fixed_strings(self):
        self.write("a.py", "alpha\r\nNEEDLE.* here\r\n")
        self.write("src/z.py", "top\n中文 needle.* 尾端")
        result = self.search.search_project_files("needle.*")
        self.assertEqual(
            result["matches"],
            [
                {"path": "a.py", "line": 2, "content": "NEEDLE.* here"},
                {"path": "src/z.py", "line": 2, "content": "中文 needle.* 尾端"},
            ],
        )
        self.assertFalse(result["truncated"])

    def test_no_cross_file_match_without_final_newline(self):
        self.write("a.py", "pre")
        self.write("b.py", "fix")
        self.assertEqual(self.search.search_project_files("prefix")["matches"], [])

    def test_unsearchable_files_do_not_hide_other_matches(self):
        self.write("a.py", b"needle\x00binary")
        self.write("b.py", b"needle\xff")
        self.write("c.py", "needle " + "x" * self.files.MAX_SEARCH_FILE_BYTES)
        self.write("d.py", b"")
        self.write("z.py", "needle valid\n")
        result = self.search.search_project_files("needle")
        self.assertEqual(result["matches"], [{"path": "z.py", "line": 1, "content": "needle valid"}])
        self.assertEqual(result["files_considered"], 5)
        self.assertFalse(result["truncated"])

    def test_candidate_and_match_limits_report_truncation(self):
        self.write("a.py", "needle\n" * 30)
        self.write("b.py", "needle\n")
        with patch.object(self.files, "MAX_SEARCH_FILES", 1):
            result = self.search.search_project_files("needle")
        self.assertEqual(result["files_considered"], 1)
        self.assertLessEqual(len(result["matches"]), self.search.MAX_MATCHES)
        self.assertTrue(result["truncated"])

    def test_match_limit_names_files_whose_matches_were_cut(self):
        # The first file fills all 20 shown matches; the other file must still be named.
        self.write("a.py", "needle\n" * 23)
        self.write("b.py", "x\nneedle\nneedle\n")
        result = self.search.search_project_files("needle")
        self.assertEqual(len(result["matches"]), self.search.MAX_MATCHES)
        self.assertEqual({match["path"] for match in result["matches"]}, {"a.py"})
        self.assertTrue(result["truncated"])
        self.assertEqual(
            result["files_with_matches"],
            [
                {"path": "a.py", "matches": 23, "shown": 20},
                {"path": "b.py", "matches": 2, "shown": 0},
            ],
        )
        self.assertTrue(result["note"].startswith("Showing 20 of 25 matches."))
        self.assertNotIn("lower bounds", result["note"])

    def test_exactly_the_match_limit_is_not_truncated(self):
        self.write("a.py", "needle\n" * self.search.MAX_MATCHES)
        result = self.search.search_project_files("needle")
        self.assertEqual(len(result["matches"]), self.search.MAX_MATCHES)
        self.assertFalse(result["truncated"])
        self.assertEqual(set(result), {"query", "matches", "files_considered", "truncated"})

    def test_counts_cut_by_the_output_limit_are_lower_bounds(self):
        self.write("a.py", "needle\n" * 80)
        self.write("b.py", "needle\n" * 80)
        with patch.object(self.search, "MAX_OUTPUT_BYTES", 8_000):
            result = self.search.search_project_files("needle")
        self.assertTrue(result["truncated"])
        counted = sum(entry["matches"] for entry in result["files_with_matches"])
        self.assertGreater(counted, self.search.MAX_MATCHES)
        self.assertLess(counted, 160)
        self.assertIn(f"of at least {counted} matches", result["note"])
        self.assertIn("lower bounds", result["note"])

    def test_rg_input_and_output_are_bounded(self):
        real_popen = subprocess.Popen
        with (
            patch.object(self.search.subprocess, "Popen", wraps=real_popen) as spawn,
            patch.object(self.search, "MAX_OUTPUT_BYTES", 1024),
        ):
            output, capped = self.search._run_rg("needle", b"needle\n" * 10000, time.monotonic() + 5)
        self.assertLessEqual(len(output), 1024)
        self.assertTrue(capped)
        self.assertEqual(spawn.call_args.args[0][-1], "-")
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])

    def test_a_capped_search_survives_ripgrep_having_already_exited(self):
        # macOS refuses to signal a group whose only process has exited and is not reaped yet.
        real_killpg = os.killpg

        def killed_then_refused(group, sent):
            real_killpg(group, sent)
            raise PermissionError(1, "Operation not permitted")

        with (
            patch.object(self.search.os, "killpg", side_effect=killed_then_refused) as kill,
            patch.object(self.search, "MAX_OUTPUT_BYTES", 1024),
        ):
            output, capped = self.search._run_rg("needle", b"needle\n" * 10000, time.monotonic() + 5)
        self.assertTrue(capped)
        self.assertLessEqual(len(output), 1024)
        kill.assert_called_once()

    def test_timeout_reaps_process_and_closes_pipes(self):
        real_popen = subprocess.Popen
        started = []

        def sleeping_process(_command, **kwargs):
            process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            started.append(process)
            return process

        try:
            with patch.object(self.search.subprocess, "Popen", side_effect=sleeping_process):
                with self.assertRaisesRegex(TimeoutError, "timed out"):
                    self.search._run_rg("needle", b"synthetic", time.monotonic() + 0.2)
            self.assertIsNotNone(started[0].poll())
            self.assertTrue(started[0].stdin.closed)
            self.assertTrue(started[0].stdout.closed)
        finally:
            for process in started:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=2)

    def test_invalid_queries_are_denied_before_scanning(self):
        with patch.object(self.search, "collect_searchable_files") as collect:
            for query in (None, 1, "", "  ", "x" * 101, "a\nb", "a\rb", "a\x00b"):
                with self.subTest(query=repr(query)), self.assertRaises(ValueError):
                    self.search.search_project_files(query)
            collect.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux /proc")
    def test_timeout_terminates_child_on_linux(self):
        real_popen = subprocess.Popen
        marker = self.base / "child.pid"
        started = []
        script = (
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen(['/bin/sleep', '30'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "Path(sys.argv[1]).write_text(str(child.pid))\n"
            "time.sleep(30)\n"
        )

        def start_parent(_command, **kwargs):
            process = real_popen([sys.executable, "-c", script, str(marker)], **kwargs)
            started.append(process)
            return process

        def running(pid):
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0]
            except FileNotFoundError:
                return False
            return state not in ("Z", "X")

        try:
            with patch.object(self.search.subprocess, "Popen", side_effect=start_parent):
                with self.assertRaises(TimeoutError):
                    self.search._run_rg("needle", b"synthetic", time.monotonic() + 1)
            self.assertTrue(marker.exists())
            child = int(marker.read_text())
            deadline = time.monotonic() + 1
            while running(child) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(running(child), "Search child process survived timeout")
        finally:
            for process in started:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)


if __name__ == "__main__":
    unittest.main()

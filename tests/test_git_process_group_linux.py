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
from project_explorer.core import git as project_git


@unittest.skipUnless(
    sys.platform.startswith("linux"),
    "Requires Linux process semantics",
)
class ProcessGroupTests(unittest.TestCase):
    def test_timeout_terminates_child(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / ".git").mkdir()
        marker = root / "child.pid"

        use_settings(self, root)

        real_popen = subprocess.Popen
        started = []

        script = f"""
import subprocess
import time
from pathlib import Path

child = subprocess.Popen(
    ["/bin/sleep", "30"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)

Path({str(marker)!r}).write_text(str(child.pid))
time.sleep(30)
"""

        def start_process(_command, **kwargs):
            process = real_popen(
                [sys.executable, "-c", script],
                **kwargs,
            )
            started.append(process)
            return process

        def is_running(pid):
            try:
                status = Path(f"/proc/{pid}/stat").read_text()
            except FileNotFoundError:
                return False

            state = status.rsplit(") ", 1)[1][0]
            return state not in ("Z", "X")

        try:
            with patch.object(
                project_git.subprocess,
                "Popen",
                side_effect=start_process,
            ):
                with patch.object(
                    project_git,
                    "GIT_TIMEOUT_SECONDS",
                    2,
                ):
                    with self.assertRaisesRegex(RuntimeError, "timed out"):
                        project_git._run_git(
                            [
                                "status",
                                "--porcelain=v1",
                                "-z",
                            ]
                        )

            self.assertEqual(len(started), 1)
            self.assertTrue(marker.exists())

            parent = started[0]
            child_pid = int(marker.read_text())

            self.assertIsNotNone(parent.poll())

            deadline = time.monotonic() + 2
            while is_running(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)

            self.assertFalse(is_running(child_pid))
            self.assertTrue(parent.stdout.closed)
            self.assertTrue(parent.stderr.closed)

        finally:
            for process in started:
                if process.poll() is None:
                    try:
                        os.killpg(
                            process.pid,
                            signal.SIGKILL,
                        )
                    except (ProcessLookupError, PermissionError):
                        process.kill()

                process.wait(timeout=2)

                for stream in (
                    process.stdout,
                    process.stderr,
                ):
                    if stream is not None and not stream.closed:
                        stream.close()

            if marker.exists():
                child_pid = int(marker.read_text())
                if is_running(child_pid):
                    try:
                        os.kill(child_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

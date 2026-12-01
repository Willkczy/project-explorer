import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from project_explorer.core import paths, read, settings


class ReadProjectFileRaceTests(unittest.TestCase):
    def test_symlink_swap_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            workspace = base / "workspace"
            workspace.mkdir()

            victim = workspace / "visible.py"
            victim.write_text(
                "print('safe')\n",
                encoding="utf-8",
            )

            outside = base / "outside.py"
            outside.write_text(
                "SECRET_CANARY = 'outside workspace'\n",
                encoding="utf-8",
            )

            with settings.override(root=workspace.resolve(strict=True), policy=None):
                real_resolve = paths.resolve_project_path

                swapped = False

                def swap_after_validation(path):
                    nonlocal swapped
                    safe_path = real_resolve(path)

                    # Simulate a race after validation.
                    victim.unlink()
                    victim.symlink_to(outside)
                    swapped = True

                    return safe_path

                with patch.object(
                    read,
                    "resolve_project_path",
                    side_effect=swap_after_validation,
                ):
                    with self.assertRaises(PermissionError):
                        read.read_project_file_content(
                            "visible.py",
                            1,
                            10,
                        )

                    self.assertTrue(swapped)
                    self.assertTrue(victim.is_symlink())
                    self.assertEqual(
                        victim.resolve(),
                        outside.resolve(),
                    )

    def test_parent_directory_symlink_swap_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            workspace = base / "workspace"
            workspace.mkdir()

            nested = workspace / "src"
            nested.mkdir()

            (nested / "visible.py").write_text(
                "print('safe')\n",
                encoding="utf-8",
            )

            outside = base / "outside"
            outside.mkdir()

            (outside / "visible.py").write_text(
                "SECRET_CANARY = 'outside'\n",
                encoding="utf-8",
            )

            with settings.override(root=workspace, policy=None):
                real_resolve = paths.resolve_project_path
                swapped = False

                def swap_after_validation(path):
                    nonlocal swapped

                    safe_path = real_resolve(path)

                    nested.rename(workspace / "src_original")
                    nested.symlink_to(
                        outside,
                        target_is_directory=True,
                    )
                    swapped = True

                    return safe_path

                with patch.object(
                    read,
                    "resolve_project_path",
                    side_effect=swap_after_validation,
                ):
                    with self.assertRaises(OSError):
                        read.read_project_file_content(
                            "src/visible.py",
                            1,
                            10,
                        )

                self.assertTrue(swapped)
                self.assertTrue(nested.is_symlink())

    def test_regular_nested_file_reads_correctly(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve() / "workspace"
            nested = workspace / "src"
            nested.mkdir(parents=True)

            (nested / "visible.py").write_text(
                "first\nsecond\nthird\n",
                encoding="utf-8",
            )

            with settings.override(root=workspace, policy=None):
                result = read.read_project_file_content(
                    "src/visible.py",
                    2,
                    3,
                )

            self.assertEqual(
                result["content"],
                "2: second\n3: third",
            )
            self.assertEqual(result["total_lines"], 3)
            self.assertEqual(result["start_line"], 2)
            self.assertEqual(result["end_line"], 3)
            self.assertFalse(result["has_more"])
            self.assertFalse(result["truncated"])

    def test_directory_rename_changes_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve() / "workspace"
            workspace.mkdir()

            allowed = workspace / "src"
            allowed.mkdir()

            excluded = workspace / ".git"
            excluded.mkdir()

            (allowed / "visible.py").write_text(
                "SAFE = True\n",
                encoding="utf-8",
            )

            (excluded / "visible.py").write_text(
                "SECRET_CANARY = 'excluded content'\n",
                encoding="utf-8",
            )

            with settings.override(root=workspace, policy=None):
                real_resolve = paths.resolve_project_path

                swapped = False

                def swap_after_validation(path):
                    nonlocal swapped
                    safe_path = real_resolve(path)

                    allowed.rename(workspace / "src_original")
                    excluded.rename(allowed)
                    swapped = True

                    return safe_path

                with patch.object(
                    read,
                    "resolve_project_path",
                    side_effect=swap_after_validation,
                ):
                    try:
                        result = read.read_project_file_content(
                            "src/visible.py",
                            1,
                            10,
                        )
                    except PermissionError:
                        pass
                    else:
                        self.assertNotIn(
                            "SECRET_CANARY",
                            result["content"],
                        )

                self.assertTrue(
                    swapped,
                    "Directory swap did not occur",
                )

    def test_directory_rename_during_open_cannot_bypass_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve() / "workspace"
            workspace.mkdir()

            allowed = workspace / "src"
            allowed.mkdir()

            excluded = workspace / ".git"
            excluded.mkdir()

            (allowed / "visible.py").write_text(
                "SAFE = True\n",
                encoding="utf-8",
            )

            (excluded / "visible.py").write_text(
                "SECRET_CANARY = 'excluded content'\n",
                encoding="utf-8",
            )

            with settings.override(root=workspace, policy=None):
                real_open = os.open
                swapped = False

                def racing_open(
                    path,
                    flags,
                    mode=0o777,
                    *,
                    dir_fd=None,
                ):
                    nonlocal swapped

                    if path == "src" and dir_fd is not None:
                        backup = workspace / "src_original"

                        allowed.rename(backup)
                        excluded.rename(allowed)

                        try:
                            fd = real_open(
                                path,
                                flags,
                                mode,
                                dir_fd=dir_fd,
                            )
                        finally:
                            allowed.rename(excluded)
                            backup.rename(allowed)

                        swapped = True
                        return fd

                    return real_open(
                        path,
                        flags,
                        mode,
                        dir_fd=dir_fd,
                    )

                with patch.object(
                    read.os,
                    "open",
                    side_effect=racing_open,
                ):
                    with self.assertRaises(PermissionError):
                        read.read_project_file_content(
                            "src/visible.py",
                            1,
                            10,
                        )

                self.assertTrue(swapped)

    def test_invalid_paths_rejected_before_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            with settings.override(root=Path(tmp).resolve(), policy=None):
                invalid_paths = [
                    r"src\visible.py",
                    "visible.py\x00suffix",
                ]

                for path in invalid_paths:
                    with self.subTest(path=repr(path)):
                        with patch.object(
                            read,
                            "_open_regular_file_no_follow",
                        ) as mocked_open:
                            with self.assertRaises(ValueError):
                                read.read_project_file_content(path)

                            mocked_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()

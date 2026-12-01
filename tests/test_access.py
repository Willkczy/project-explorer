import unittest

from project_explorer.core.access import is_allowed_file


class AccessPolicyTests(unittest.TestCase):
    def test_normal_source_files(self):
        allowed = [
            "src/auth.py",
            "app/page.tsx",
            "spike/session.mts",
            "lib/config.cts",
            ".github/workflows/ci.yml",
        ]

        for path in allowed:
            with self.subTest(path=path):
                self.assertTrue(is_allowed_file(path))

    def test_known_sensitive_files(self):
        blocked = [
            ".env",
            "secrets.txt",
            ".git/config",
        ]

        for path in blocked:
            with self.subTest(path=path):
                self.assertFalse(is_allowed_file(path))

    def test_sensitive_filename_variants(self):
        blocked = [
            "config/credentials.backup.json",
            "ops/secrets.production.yaml",
            "config/passwords.old.txt",
        ]

        for path in blocked:
            with self.subTest(path=path):
                self.assertFalse(
                    is_allowed_file(path),
                    f"Sensitive file was allowed: {path}",
                )


if __name__ == "__main__":
    unittest.main()

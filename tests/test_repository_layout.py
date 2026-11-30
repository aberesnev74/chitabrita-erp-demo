import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RepositoryLayoutTest(unittest.TestCase):
    def test_required_layout_exists(self):
        for path in (
            "README.md",
            ".gitignore",
            ".env.example",
            "src/chitabrita_erp/__init__.py",
            "tests",
            "migrations",
            "ops",
            "deploy",
        ):
            self.assertTrue((ROOT / path).exists(), path)

    def test_gitignore_excludes_secrets_and_backups(self):
        text = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in (".env", "*.dump", "*.backup", "pgdata/"):
            self.assertIn(pattern, text)


if __name__ == "__main__":
    unittest.main()

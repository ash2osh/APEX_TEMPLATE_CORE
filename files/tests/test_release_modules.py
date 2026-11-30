"""The shape of the release modules: `scripts.release` stays the facade, and no module grows back into a monolith."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

import _no_real_sqlcl  # noqa: F401  (keeps tests away from a real SQLcl)

from scripts import release

ROOT = Path(__file__).resolve().parents[1]


class ReleaseModuleTests(unittest.TestCase):
    def test_release_reexports_the_names_tests_use(self) -> None:
        used: set[str] = set()
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if not any(
                isinstance(node, ast.ImportFrom) and node.module == "scripts"
                and any(alias.name == "release" and alias.asname is None for alias in node.names)
                for node in ast.walk(tree)
            ):
                continue
            used.update(
                node.attr for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "release"
            )
        self.assertIn("main", used)
        self.assertEqual([], sorted(name for name in used if not hasattr(release, name)))

    def test_release_modules_stay_small(self) -> None:
        for path in sorted((ROOT / "scripts").glob("release*.py")):
            ceiling = 350 if path.name == "release.py" else 900
            with self.subTest(module=path.name):
                self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), ceiling)


if __name__ == "__main__":
    unittest.main()
